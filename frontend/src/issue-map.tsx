import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  divIcon, featureGroup, geoJSON, map as createMap, marker, tileLayer, type Map as LeafletMap,
} from "leaflet";
import type { GeoJsonObject } from "geojson";
import "leaflet/dist/leaflet.css";
import stateBoundaries from "../../backend/data/south-india-states.json?raw";
import { api, categories, statusLabels, type PublicIssue } from "./api";

type Tiles = {url: string; attribution: string; attribution_url: string};
type MapMeta = {map_tiles: Tiles};

const COLORS: Record<string, string> = {
  roads: "#5945c5",
  sanitation: "#b86330",
  drainage: "#167a83",
  lighting: "#996711",
  parks: "#287853",
};
const SOUTH_INDIA: GeoJsonObject = JSON.parse(stateBoundaries);
const BOUNDARY_CREDIT = '<a href="https://www.geoboundaries.org/api/current/gbOpen/IND/ADM1/">State boundaries: DataMeet / geoBoundaries</a>';

function attributionHtml(tiles: Tiles) {
  const parent = document.createElement("span");
  const url = URL.canParse(tiles.attribution_url) ? new URL(tiles.attribution_url) : null;
  if (url?.protocol === "https:") {
    const link = document.createElement("a");
    link.href = url.href;
    link.textContent = tiles.attribution;
    parent.append(link);
  } else {
    parent.textContent = tiles.attribution;
  }
  return parent.innerHTML;
}

function markerPopup(issues: PublicIssue[]) {
  const list = document.createElement("ul");
  list.className = "issue-map-popup";
  for (const issue of issues) {
    const item = document.createElement("li");
    const title = document.createElement("strong");
    title.textContent = categories[issue.category] || "Public issue";
    const description = document.createElement("small");
    description.textContent = [issue.id, statusLabels[issue.status]].join(" · ");
    item.append(title, description);
    list.append(item);
  }
  return list;
}

type Pin = {lat: number; lng: number};
type MapProps = {issues: PublicIssue[]; compact?: boolean; focus?: string; onPick?: (pin: Pin) => void; selectedPin?: Pin};

function IssueMapCanvas({issues, tiles, compact, focus, onPick, selectedPin}: MapProps & {tiles: Tiles}) {
  const container = useRef<HTMLDivElement>(null);
  const activeMap = useRef<LeafletMap | null>(null);
  const [tilesUnavailable, setTilesUnavailable] = useState(false);
  const hasMarkers = issues.length > 0;
  const regionBounds = useRef<ReturnType<LeafletMap["getBounds"]> | null>(null);
  const [locationError, setLocationError] = useState("");
  function locate() {
    if (!window.isSecureContext) {
      setLocationError("Open JanSetu over HTTPS or at http://127.0.0.1 on this device to use location.");
      return;
    }
    if (!navigator.geolocation) {
      setLocationError("This browser does not support location access. Try Chrome or Safari.");
      return;
    }
    setLocationError("");
    navigator.geolocation.getCurrentPosition(({coords}) => {
      if (!regionBounds.current?.contains([coords.latitude, coords.longitude])) {
        setLocationError("Your current location is outside the map region.");
        return;
      }
      const pin = {lat: coords.latitude, lng: coords.longitude};
      activeMap.current?.setView([pin.lat, pin.lng], 14);
      onPick?.(pin);
      setLocationError("");
    }, error => {
      if (error.code === 1) {
        setLocationError("Location permission was denied or blocked. Allow Location for this site, or open JanSetu in Chrome or Safari.");
      } else if (error.code === 3) {
        setLocationError("Location timed out. Check that Location Services are on, then try again.");
      } else {
        setLocationError("Your device couldn’t determine its location. Check Location Services and Wi-Fi, then try again.");
      }
    }, {timeout: 20000, maximumAge: 60000});
  }

  useEffect(() => {
    if (!container.current) return;
    const map = createMap(container.current, {scrollWheelZoom: false, minZoom: 2, maxZoom: 19});
    activeMap.current = map;
    const layer = tileLayer(tiles.url, {
      attribution: attributionHtml(tiles), maxZoom: 19, updateWhenIdle: true,
      referrerPolicy: "strict-origin-when-cross-origin",
    });
    layer.on("tileerror", () => setTilesUnavailable(true));
    layer.on("tileload", () => setTilesUnavailable(false));
    layer.addTo(map);
    const states = geoJSON(SOUTH_INDIA, {interactive: false, attribution: BOUNDARY_CREDIT,
      style: {color: "#593eb4", weight: 2, fillOpacity: .05}}).addTo(map);
    const region = states.getBounds();
    map.setMaxBounds(region.pad(.35));
    map.fitBounds(region, {padding: [16, 16], animate: false});
    map.setMinZoom(map.getZoom());
    regionBounds.current = region;
    if (!focus && !onPick) {
      void navigator.permissions?.query({name: "geolocation"}).then(permission => {
        if (permission.state === "granted" && activeMap.current === map) locate();
      }).catch(() => undefined);
    }
    const resize = new ResizeObserver(() => map.invalidateSize({pan: false}));
    resize.observe(container.current);
    return () => {
      resize.disconnect();
      map.remove();
      activeMap.current = null;
    };
  }, [tiles]);

  useEffect(() => {
    const map = activeMap.current;
    if (!map || !onPick) return;
    const pick = ({latlng}: {latlng: Pin}) => onPick({lat: latlng.lat, lng: latlng.lng});
    map.on("click", pick);
    return () => {map.off("click", pick);};
  }, [onPick, tiles]);

  useEffect(() => {
    if (!activeMap.current || !selectedPin) return;
    const point = marker([selectedPin.lat, selectedPin.lng], {
      icon: divIcon({className: "issue-map-dot", html: "✓", iconSize: [30, 30]}),
    }).addTo(activeMap.current);
    return () => {point.remove();};
  }, [selectedPin, tiles]);

  useEffect(() => {
    const map = activeMap.current;
    if (!map) return;
    const groups = new Map<string, PublicIssue[]>();
    for (const issue of issues) {
      const key = [issue.lat, issue.lng].join(",");
      const existing = groups.get(key);
      if (existing) existing.push(issue);
      else groups.set(key, [issue]);
    }
    const pins = featureGroup().addTo(map);
    for (const items of groups.values()) {
      const [issue] = items;
      const dot = document.createElement("span");
      dot.className = "issue-map-dot";
      dot.style.backgroundColor = items.length === 1 ? COLORS[issue.category] || COLORS.roads : "#413498";
      dot.textContent = items.length === 1 ? "•" : String(items.length);
      dot.setAttribute("aria-hidden", "true");
      const label = items.length === 1 ? `${categories[issue.category] || "Public issue"} ${issue.id}` :
        `${items.length} public issues at this approximate location`;
      const pin = marker([issue.lat, issue.lng], {
        title: label,
        icon: divIcon({className: "issue-map-marker", html: dot, iconSize: [30, 30]}),
      }).addTo(pins).bindPopup(markerPopup(items), {maxHeight: 180});
      pin.getElement()?.setAttribute("aria-label", label);
    }
    return () => {pins.remove();};
  }, [issues, tiles]);

  useEffect(() => {
    const target = focus && issues.find(issue => issue.id === focus);
    if (target) activeMap.current?.setView([target.lat, target.lng], 14);
  }, [focus, issues, tiles]);

  return <><div className="button-line"><button type="button" className="button outline" onClick={locate}>{onPick ? "Use current location" : "Near me"}</button>
    {!onPick && <button type="button" className="button outline" onClick={() => {
      if (regionBounds.current) activeMap.current?.fitBounds(regionBounds.current);
    }}>Show South India</button>}</div>
    {locationError && <p role="status">{locationError}</p>}
    <div className={`map ${compact ? "compact" : ""}`}>
    <div className="issue-map-canvas" ref={container} role="region" aria-label="Map of approximate public complaint locations in South India"/>
    <p className="issue-map-note" role="status">{tilesUnavailable ? "Street map tiles are unavailable." :
      onPick ? "Tap the map where the issue happened." : hasMarkers ? "Public locations are approximate." : "No public issues with coordinates in South India."}</p>
  </div></>;
}

export default function IssueMap(props: MapProps) {
  const meta = useQuery({queryKey: ["meta"], queryFn: () => api<MapMeta>("/meta"), staleTime: 60000});
  return meta.data?.map_tiles ? <IssueMapCanvas tiles={meta.data.map_tiles} {...props}/> :
    <p role="status">{meta.isError ? "Map configuration is unavailable." : "Loading the street map…"}</p>;
}
