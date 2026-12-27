from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from typing_extensions import Annotated

Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=250)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
Key = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
Keys = Annotated[list[Key], Field(max_length=8)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Input):
    email: Annotated[str, StringConstraints(strip_whitespace=True, max_length=254, pattern=r"^[^ @]+@[^ @]+\.[^ @]+$")]
    password: Annotated[str, StringConstraints(min_length=1, max_length=256)]


class Register(Login):
    name: Short


class AdminRegister(Register):
    invitation: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    department: Annotated[str | None, StringConstraints(pattern=r"^(roads|sanitation|drainage|lighting|parks)$")] = None


class Place(Input):
    label: Short
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)

    @model_validator(mode="after")
    def coordinates_pair(self):
        if (self.lat is None) != (self.lng is None):
            raise ValueError("Both coordinates are required")
        return self


class MapPin(Input):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class Chat(Input):
    text: str = Field(default="", max_length=4000)
    media_ids: Keys = Field(default_factory=list)
    transcripts: Keys = Field(default_factory=list)
    place: Place | None = None
    text_only: bool = False
    restart: bool = False
    public: bool = False
    pin: MapPin | None = None


class ComplaintEdit(Input):
    description: Text
    location: Short


class FiledComplaintEdit(ComplaintEdit):
    expected_updated_at: datetime


class Approval(Input):
    draft_id: Key
    approved: Literal[True]
    public: bool = False
    pin: MapPin | None = None
    place: Place | None = None


class Action(Input):
    action: Literal["start", "resolve", "confirm", "dispute", "community", "evidence", "escalate"]
    note: str = Field(default="", max_length=4000)
    media_ids: Keys = Field(default_factory=list)
    approved: Literal[True]


class Preferences(Input):
    verify: bool
    nearby: bool
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)


class CommunityResponse(Input):
    outcome: Literal["fixed", "unresolved"]
    feedback: Text
    media_ids: Keys = Field(min_length=1)
    approved: Literal[True]


class Settings(Input):
    consistency: float = Field(ge=.4, le=1)
    priority_threshold: int = Field(ge=1, le=100)
    verification_km: float = Field(gt=0, le=25)
    verification_hours: int = Field(ge=1, le=720)
    sla_hours: int = Field(ge=1, le=720)
    image_mb: int = Field(ge=1, le=8)
    audio_mb: int = Field(ge=1, le=24)
    languages: Annotated[str, StringConstraints(pattern=r"^[a-z]{2,3}(,[a-z]{2,3})*$", max_length=150)]


class Credential(Input):
    key: Annotated[str, StringConstraints(strip_whitespace=True, min_length=8, max_length=1024)]
