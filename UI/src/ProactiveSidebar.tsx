import { useState } from "react";
import { Icon, type Glyph } from "./Visuals";
import type { ProactiveNavigation, ProactiveTab } from "./ProactiveInbox";

type Row = ProactiveNavigation["chats"][number];
type Section = {
  key: ProactiveTab;
  label: string;
  icon: Glyph;
  rows?: Row[];
  count?: number;
};

export function ProactiveSidebar({ navigation, tab, caseId, close, hrefPrefix = "", onNavigate }: {
  navigation: ProactiveNavigation;
  tab: ProactiveTab;
  caseId?: string;
  close: () => void;
  hrefPrefix?: string;
  onNavigate?: () => void;
}) {
  const [collapsed, setCollapsed] = useState<Partial<Record<ProactiveTab, boolean>>>({});
  const [showAll, setShowAll] = useState<Partial<Record<ProactiveTab, boolean>>>({});
  const sections: Section[] = [
    { key: "chats", label: "Chats", icon: "message", rows: navigation.chats },
    { key: "runs", label: "Incidents", icon: "wave", rows: navigation.incidents },
    { key: "review", label: "Review", icon: "verified", count: navigation.loaded ? navigation.pendingReviews : undefined },
    { key: "reports", label: "Reports", icon: "file", rows: navigation.reports },
  ];
  const hrefFor = (href: string) => href.startsWith("#") ? hrefPrefix + href : href;
  return <aside id="rail" aria-label="Proactive sidebar">
    <div className="brandRow proRailHeader">
      <span>Workspace</span>
      <button type="button" className="icon" aria-label="Close sidebar" onClick={close}><Icon name="panel" /></button>
    </div>
    <nav className="proRailNav" aria-label="Proactive sections">
      {sections.map(({ key, label, icon, rows, count }) => {
        const sectionHref = key === "runs" ? "#/proactive" : "#/proactive?tab=" + key;
        const selected = key === tab;
        const expanded = !collapsed[key];
        const visibleRows = showAll[key] ? rows : rows?.slice(0, 5);
        return <section key={key} aria-label={label}>
          <div className={"proNavHeading" + (selected ? " selected" : "")}>
            <a className="proSectionLink" href={hrefFor(sectionHref)} aria-current={selected && !caseId ? "page" : undefined}
              onClick={() => {
                setCollapsed(previous => ({ ...previous, [key]: false }));
                onNavigate?.();
              }}>
              <Icon name={icon} /><span>{label}</span>{count !== undefined && count > 0 && <small aria-label={count + " pending"}>{count}</small>}
            </a>
            {!!rows?.length && <button type="button" className="icon proSectionToggle"
              aria-label={(expanded ? "Collapse " : "Expand ") + label} aria-expanded={expanded} aria-controls={"rail-" + key}
              onClick={() => setCollapsed(previous => ({ ...previous, [key]: expanded }))}>
              <Icon name={expanded ? "down" : "right"} />
            </button>}
          </div>
          {!!rows?.length && <ul id={"rail-" + key} hidden={!expanded} className="proRailRows">
            {visibleRows?.map(row => <li key={row.id}><a href={hrefFor(row.href)} onClick={onNavigate} title={row.fullTitle || row.title}
              aria-current={row.id === caseId && selected ? "page" : undefined}>
              <span>{row.title}</span>
            </a></li>)}
            {rows.length > 5 && <li><button type="button" className="proMoreRows"
              aria-label={(showAll[key] ? "Show fewer " : "Show all ") + label.toLowerCase()}
              onClick={() => setShowAll(previous => ({ ...previous, [key]: !previous[key] }))}>
              {showAll[key] ? "Show fewer" : "Show all " + rows.length}
            </button></li>}
          </ul>}
        </section>;
      })}
    </nav>
  </aside>;
}
