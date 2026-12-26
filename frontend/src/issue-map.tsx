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

function IssueMapCanvas({issues, tiles, compact}: {issues: PublicIssue[]; tiles: Tiles; compact: boolean}) {
  const container = useRef<HTMLDivElement>(null);
  const activeMap = useRef<LeafletMap | null>(null);
  const [tilesUnavailable, setTilesUnavailable] = useState(false);
  const hasMarkers = issues.length > 0;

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

  return <div className={`map ${compact ? "compact" : ""}`}>
    <div className="issue-map-canvas" ref={container} role="region" aria-label="Map of approximate public complaint locations in South India"/>
    <p className="issue-map-note" role="status">{tilesUnavailable ? "Street map tiles are unavailable." :
      hasMarkers ? "Locations are approximate." : "No public issues with coordinates in South India."}</p>
  </div>;
}

export default function IssueMap({issues, compact = false, focus}: {issues: PublicIssue[]; compact?: boolean; focus?: string}) {
  const meta = useQuery({queryKey: ["meta"], queryFn: () => api<MapMeta>("/meta"), staleTime: 60000});
  return meta.data?.map_tiles ? <IssueMapCanvas tiles={meta.data.map_tiles} issues={focus && issues.some(issue => issue.id === focus) ? issues.filter(issue => issue.id === focus) : issues} compact={compact}/> :
    <div className={`map ${compact ? "compact" : ""}`}><p className="issue-map-note" role="status">
      {meta.isError ? "Map configuration is unavailable." : "Loading the street map…"}</p></div>;
}
