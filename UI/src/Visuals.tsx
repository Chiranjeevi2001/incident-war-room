const icons = {
  zoomIn: "M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0m-2 5 6 6M7 10h6m-3-3v6",
  zoomOut: "M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0m-2 5 6 6M7 10h6",
  moon: "M20.8 14A9 9 0 0 1 10 3.2 9 9 0 1 0 20.8 14Z",
  sun: "M16 12a4 4 0 1 1-8 0 4 4 0 1 1 8 0ZM12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5",
  panel:
    "M4 4h16a1 1 0 011 1v14a1 1 0 01-1 1H4a1 1 0 01-1-1V5a1 1 0 011-1ZM9 4v16",
  edit: "M14 5H6a3 3 0 00-3 3v10a3 3 0 003 3h10a3 3 0 003-3v-7M18 3a2.12 2.12 0 013 3l-9 9-4 1 1-4z",
  send: "M12 20V4m-7 7 7-7 7 7",
  menu: "M4 7h16M4 12h16M4 17h16",
  more: "M5 12h.2m6.7 0h.2m6.7 0h.2",
  arrow: "M5 12h14m-6-6 6 6-6 6",
  return: "M20 5v8a2 2 0 01-2 2H4m6-6-6 6 6 6",
  pin: "m15 3 6 6-3 1-4 5-1 5-9-9 5-1 5-4zM3 21l6-6",
  branch:
    "M5 7v10m14-7v1a6 6 0 01-6 6H8M5 7a2 2 0 110-4 2 2 0 010 4Zm0 14a2 2 0 110-4 2 2 0 010 4Zm14-11a2 2 0 110-4 2 2 0 010 4Z",
  wave: "M2 12h4l3-8 5 16 3-8h5",
  bars: "M4 19V9m5 10V4m5 15v-6m5 6V7",
  grid: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  stop: "M6 6h12v12H6z",
  trash: "M4 6h16M9 6V4h6v2M6 6l1 15h10l1-15M10 10v7m4-7v7",
  chevron: "M6 15l6-6 6 6",
  download: "M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4",

  down: "M6 9l6 6 6-6",
  plus: "M12 5v14M5 12h14",
  close: "M6 6l12 12M18 6L6 18",
  right: "M9 6l6 6-6 6",
  back: "M20 12H4m7-7-7 7 7 7",
  open: "M6 18 18 6M7 6h11v11",
  check: "m5 12 4.5 4.5L19 7",
  flask:
    "M9 3h6M10 3v7L4 19a1.4 1.4 0 0 0 1 2h14a1.4 1.4 0 0 0 1-2l-6-9V3M8 14h8",
  history: "M3 5v5h5M3.3 10A9 9 0 1 1 4 16M12 7v5l3 2",
  clock: "M21 12A9 9 0 1 1 3 12a9 9 0 1 1 18 0M12 7v5l3.5 2",
  date: "M6 5h12q3 0 3 3v10q0 3-3 3H6q-3 0-3-3V8q0-3 3-3M7 3v4M17 3v4M3 10h18",
  boxes: "M3 7l9-4 9 4-9 4zM3 12l9 4 9-4M3 17l9 4 9-4",
  pending: "M12 3a9 9 0 1 0 0 18 9 9 0 1 0 0-18M12 7v5l3 2",
  verified: "M3 12a9 9 0 1 1 18 0 9 9 0 1 1-18 0m5 0 3 3 5-6",
  crosshair:
    "M20 12a8 8 0 1 1-16 0 8 8 0 1 1 16 0M12 2v4m0 12v4M2 12h4m12 0h4M14 12a2 2 0 1 1-4 0 2 2 0 1 1 4 0",
  info: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 11v5m0-9v.3",
  config: "M3 7h4m4 0h10M3 17h10m4 0h4M7 5v4h4V5zM13 15v4h4v-4z",
  data: "M4 6c0-4 16-4 16 0s-16 4-16 0v12c0 4 16 4 16 0V6M4 12c0 4 16 4 16 0",
  retry: "M20 7v5h-5M20 12a8 8 0 1 0-2 5",
  alert: "M12 3 2 20h20zM12 9v4m0 3v.1",
  fail: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M9 9l6 6m0-6-6 6",
  chart: "M4 18v-4m5 4V6m5 12v-8m5 8V3",
  trace: "M3 4h9v3H3zM7 10h13v3H7zM11 16h6v3h-6z",
  book: "M4 6q0-3 3-3h12v14H7q-3 0-3 2.2V6Zm0 13q0 2 3 2h12M8 7h7M8 10h5",
  file: "M5 3h9l5 5v13H5zM14 3v6h5M9 13h6M9 16h5",
  message: "M4 4h16v13H9l-5 4zM8 9h8m-8 4h5",
  search: "M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0m-2 5 6 6",
  copy: "M9 8h11v13H9zM5 17H4V3h11v1",
  pulse: "M2 12h5l3-9 4 18 3-9h5",
  play: "M7 4v16l12-8z",
  person: "M16 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0M4 21q0-7 8-7t8 7",
};
export type Glyph = keyof typeof icons;
export function Icon({ name }: { name: Glyph }) {
  return (
    <svg
      viewBox="0 0 24 24"
      aria-hidden="true"
      className="ico"
      data-glyph={name}
    >
      <path d={icons[name]} />
    </svg>
  );
}
export function Mark() {
  return (
    <svg className="emblem" viewBox="0 0 32 32" fill="none" aria-hidden="true">
      <path
        stroke="currentColor"
        strokeWidth="3.2"
        strokeLinecap="round"
        d="M2.5 18 10 7M5.8 24 18.3 5.5M13.8 26.5 26.3 8M22 25 29.5 14"
      />
    </svg>
  );
}
export function Weave() {
  return (
    <div id="weave" aria-hidden="true">
      <svg viewBox="0 0 176 82" fill="none">
        {Array.from({ length: 19 }, (_, i) => {
          const t = i / 18;
          return (
            <path
              key={i}
              d={`M2 ${45 - 9 * t} C 33 ${47 + 16 * t} 42 ${-20 + 58 * t} 69 ${28 + 31 * t} S 102 ${73 - 47 * t} 119 ${37 - 13 * t} S 145 ${39 + 29 * t} 174 ${41 - 4 * t}`}
              stroke={i < 6 ? "#b28769" : i < 11 ? "#779693" : "#45786b"}
              strokeWidth="1.1"
              opacity=".83"
              strokeLinecap="round"
            />
          );
        })}
      </svg>
    </div>
  );
}
