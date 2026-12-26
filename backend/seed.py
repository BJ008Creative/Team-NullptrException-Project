import argparse
import getpass
import os
import struct
import zlib
from datetime import timedelta

from pwdlib import PasswordHash
from sqlalchemy import select

from .agent import policies
from .db import (
    DEMO, Complaint, Department, Draft, Link, Media, Membership, Policy, Preference,
    Session, User, Verification, now,
)
from .services import DEPARTMENTS, MEDIA_ROOT, attach, provenance, submit_draft, transition

DEFAULT_EMAILS = {
    "citizen": ("Maya Torres", "citizen@civicdesk.test"),
    "volunteer": ("Jordan Lee", "volunteer@civicdesk.test"),
    "neighbor": ("Nia Parker", "neighbor@civicdesk.test"),
    "roads": ("Sam Rivera", "roads@civicdesk.test"),
}
SAMPLES = {
    "roads": [
        ("Deep pothole by Oak Avenue library", "Oak Avenue", "AdminVerified", "high"),
        ("Cracked sidewalk beside Maple Crossing", "Maple Crossing", "WorkInProgress", "high"),
        ("Loose paving on the Cedar Square crossing", "Cedar Square", "NotResolved", "normal"),
        ("Uneven path at Brookside School", "Brookside School", "Completed", "normal"),
        ("Road dip across the Willow bus stop", "Willow Stop", "NotResolved", "low"),
    ],
    "sanitation": [
        ("Overflowing bins at West Market", "West Market", "WorkInProgress", "normal"),
        ("Discarded furniture beside River Walk", "River Walk", "NotResolved", "normal"),
        ("Missed waste collection at Elm Square", "Elm Square", "Completed", "low"),
        ("Broken glass beside Station Plaza bins", "Station Plaza", "NotResolved", "high"),
        ("Litter on Laurel pedestrian path", "Laurel Path", "AdminVerified", "low"),
    ],
    "drainage": [
        ("Storm drain backs up on Oak Avenue", "Oak Avenue", "WorkInProgress", "high"),
        ("Standing water at Garden Lane", "Garden Lane", "NotResolved", "normal"),
        ("Clogged catch basin on Market Street", "Market Street", "Completed", "high"),
        ("Water pooling along the Elm footbridge", "Elm Footbridge", "NotResolved", "low"),
        ("Blocked culvert behind Riverside Park", "Riverside Park", "WorkInProgress", "high"),
    ],
    "lighting": [
        ("Streetlight out beside Harbor Walk", "Harbor Walk", "WorkInProgress", "high"),
        ("Flickering light above Ash Lane crossing", "Ash Lane", "NotResolved", "normal"),
        ("Dark footpath at Birch Triangle", "Birch Triangle", "AdminVerified", "normal"),
        ("Streetlight outages at Juniper Circle", "Juniper Circle", "Completed", "normal"),
        ("Broken light near Hillcrest steps", "Hillcrest Steps", "NotResolved", "high"),
    ],
    "parks": [
        ("Loose bench at Meadow Park", "Meadow Park", "Completed", "low"),
        ("Fallen branch blocks North Green path", "North Green", "WorkInProgress", "high"),
        ("Broken playground gate at Willow Park", "Willow Park", "NotResolved", "high"),
        ("Damaged park fence near Birch Field", "Birch Field", "NotResolved", "normal"),
        ("Exposed roots on a Lakeside Park path", "Lakeside Park", "AdminVerified", "normal"),
    ],
}


def png(width, height, sample):
    def chunk(kind, payload):
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        for x in range(width):
            rows.extend(sample(x / width, y / height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 8)) + chunk(b"IEND", b""))


def fixture_image(repaired):
    def pixel(x, y):
        if y < .3:
            return (182, 204, 218)
        if abs(x - .5) > (y + .05) * .5:
            return (105, 134, 94)
        if ((x - .63) / .14)**2 + ((y - .68) / .09)**2 < 1:
            return (113, 119, 129) if repaired else (47, 49, 55)
        if abs(x - .50) < .013 and int(y * 23) % 3:
            return (218, 193, 120)
        grain = int((x * 791 + y * 521) % 11)
        return (121 + grain, 123 + grain, 130 + grain)
    return png(440, 250, pixel)


def icon(size):
    def pixel(x, y):
        for cx, cy in ((.5, .38), (.5, .49), (.5, .60)):
            d = abs(x - cx) + abs(y - cy) * 1.65
            if .246 < d < .274 and (cy == .38 or y >= cy):
                return (255, 255, 255)
        return (88, 66, 213)
    return png(size, size, pixel)


def media_fixture(db, user, name, repaired=False):
    data = fixture_image(repaired)
    media = Media(owner_id=user.id, mime="image/png", name=name, size=len(data))
    db.add(media)
    db.flush()
    MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
    (MEDIA_ROOT / media.id).write_bytes(data)
    provenance(db, user, "image", "system-generated", "image", {"synthetic": True, "name": name}, media=media.id)
    return media


def reference_data(db):
    for key, name in DEPARTMENTS.items():
        db.merge(Department(id=key, name=name))
    for section, text in policies():
        db.merge(Policy(section=section, text=text))


def new_admin(db, name, email, password, departments, developer=False):
    if len(password) < 12:
        raise SystemExit("The password must contain at least 12 characters.")
    if db.scalar(select(User.id).where(User.email == email.lower())):
        raise SystemExit("An account with this email already exists.")
    user = User(name=name, email=email.lower(), password=PasswordHash.recommended().hash(password),
                role="admin", developer=developer)
    db.add(user)
    db.flush()
    for department in departments:
        db.add(Membership(user_id=user.id, department_id=department))
    return user


def create_demo(db, password):
    if not DEMO:
        raise SystemExit("Set APP_MODE=demo to seed synthetic accounts.")
    if len(password) < 12:
        raise SystemExit("Set DEMO_PASSWORD with at least 12 characters.")
    if db.scalar(select(User.id).where(User.email == DEFAULT_EMAILS["citizen"][1])):
        return
    citizens = {}
    for key in ("citizen", "volunteer", "neighbor"):
        name, email = DEFAULT_EMAILS[key]
        user = User(name=name, email=email, password=PasswordHash.recommended().hash(password), role="citizen")
        db.add(user)
        citizens[key] = user
    db.flush()
    admins = {}
    for department, title in DEPARTMENTS.items():
        name, email = DEFAULT_EMAILS.get(department, (f"{title} Demo Admin", f"{department}@civicdesk.test"))
        admins[department] = new_admin(db, name, email, password, [department], department == "roads")
    citizen = citizens["citizen"]
    volunteer = citizens["volunteer"]
    db.add(Preference(user_id=volunteer.id, verify=True, nearby=True, lat=40.72, lng=-73.98))
    db.flush()
    road = drainage = None
    for index, (department, items) in enumerate(SAMPLES.items()):
        for offset, (title, location, status, urgency) in enumerate(items):
            owner = citizen if offset < 3 and department in {"roads", "sanitation"} else citizens["neighbor"]
            lat = 40.72 + ((offset + index) % 3 - 1) * .01
            lng = -73.98 + ((offset + 2 * index) % 3 - 1) * .01
            synthetic = department == "roads" and offset == 0
            if synthetic:
                lat, lng = 40.72, -73.98
            image = media_fixture(db, owner, "synthetic-roads-pothole.png") if synthetic else None
            data = {"title": title, "description": title + ".", "original": title + ".", "location": location,
                    "lat": lat, "lng": lng, "category": department, "urgency": urgency,
                    "media_ids": [image.id] if image else [], "public": offset < 3, "synthetic": True}
            draft = Draft(owner_id=owner.id, data=data)
            db.add(draft)
            db.flush()
            issue, _ = submit_draft(db, owner, draft.id)
            issue.created_at = now() - timedelta(hours=3 + index * 6 + offset)
            issue.updated_at = now() - timedelta(minutes=offset * 14 + index)
            if offset == 0 and department == "roads":
                road = issue
            if (department, offset) in {("roads", 0), ("roads", 1), ("sanitation", 0)}:
                supporter = citizens["neighbor"]
                duplicate = Draft(owner_id=supporter.id, data=data | {"media_ids": []})
                db.add(duplicate)
                db.flush()
                submit_draft(db, supporter, duplicate.id)
            if department == "drainage" and offset == 0:
                drainage = issue
            admin = admins[department]
            if status == "WorkInProgress":
                transition(db, admin, issue, status, "The department started work.")
            if status in ("AdminVerified", "Completed"):
                issue.resolution = "The department addressed the reported problem. This repair is part of the synthetic demo."
                after = media_fixture(db, admin, "synthetic-repair-illustration.png", repaired=True)
                evidence = attach(db, issue, [after], "resolution")
                transition(db, admin, issue, "AdminVerified", "The department submitted repair evidence.", evidence)
                if status == "Completed":
                    transition(db, owner, issue, "Completed", "A reporter confirmed the repair.")
    if road and drainage:
        db.add(Link(primary_id=road.id, related_id=drainage.id))
        road.verification_state = "awaiting_community"
        db.add(Verification(complaint_id=road.id, citizen_id=volunteer.id, expires_at=now() + timedelta(hours=41)))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("reference", "demo", "admin", "icons"))
    parser.add_argument("--name")
    parser.add_argument("--email")
    parser.add_argument("--department", action="append", choices=DEPARTMENTS)
    parser.add_argument("--developer", action="store_true")
    args = parser.parse_args()
    if args.mode == "icons":
        from .db import ROOT
        for size in (192, 512):
            (ROOT / f"frontend/public/icon-{size}.png").write_bytes(icon(size))
        return
    with Session.begin() as db:
        reference_data(db)
        if args.mode == "demo":
            create_demo(db, os.getenv("DEMO_PASSWORD") or getpass.getpass("New demo password: "))
        elif args.mode == "admin":
            if not all((args.name, args.email, args.department)):
                parser.error("admin requires --name, --email and at least one --department")
            new_admin(db, args.name, args.email, getpass.getpass("New administrator password: "),
                      args.department, args.developer)


if __name__ == "__main__":
    main()
