import { useEffect, useId, useRef, useState } from "react";
import type { ActivityIssue } from "../api";

const issueTime = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" });

export default function IssueTrack({ issues, start, end }: { issues: ActivityIssue[]; start: number; end: number }) {
  const track = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(0);
  const [hovered, setHovered] = useState<string>();
  const [focused, setFocused] = useState<string>();
  const [pinned, setPinned] = useState<string>();
  const tooltipId = useId();
  const active = hovered ?? pinned ?? focused;

  useEffect(() => {
    const element = track.current;
    if (!element) return;
    const observer = new ResizeObserver(([entry]) => setWidth(entry.contentRect.width));
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    if (!active) return;
    const dismiss = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      if (document.activeElement === document.getElementById(tooltipId)) {
        track.current?.querySelector<HTMLButtonElement>('.issue-point[aria-expanded="true"]')?.focus();
      }
      setHovered(undefined);
      setFocused(undefined);
      setPinned(undefined);
    };
    window.addEventListener("keydown", dismiss);
    return () => window.removeEventListener("keydown", dismiss);
  }, [active, tooltipId]);

  const groups: { position: number; issues: ActivityIssue[] }[] = [];
  for (const issue of issues) {
    const position = (Date.parse(issue.at) - start) / (end - start);
    const last = groups.at(-1);
    // Keep touch targets apart without moving the first event off its timestamp.
    if (last && (position - last.position) * width < 36) last.issues.push(issue);
    else groups.push({ position, issues: [issue] });
  }

  return <div className="issue-track" aria-label="Recorded issues">
    <div className="issue-track-caption">
      <strong>Issues <span>{issues.length}</span></strong>
      <span>{issues.length ? "Hover, focus or tap a marker for details" : "No issues recorded in this window"}</span>
    </div>
    <div ref={track} className="issue-track-line" hidden={issues.length === 0}>
      {groups.map(group => {
        const key = group.issues[0].at;
        const open = active === key;
        const count = group.issues.length;
        const left = `${100 * group.position}%`;
        return <div key={key}
          onPointerEnter={event => { if (event.pointerType === "mouse") setHovered(key); }}
          onPointerLeave={() => setHovered(undefined)}
          onBlur={event => {
            if (event.currentTarget.contains(event.relatedTarget)) return;
            setFocused(undefined);
            setPinned(undefined);
          }}>
          <button type="button" className="issue-point" style={{ left }}
            aria-label={`${count === 1 ? group.issues[0].title : `${count} issues starting`} at ${issueTime.format(new Date(key))}`}
            aria-expanded={open} aria-controls={open ? tooltipId : undefined}
            onFocus={event => { if (event.currentTarget.matches(":focus-visible")) setFocused(key); }}
            onClick={event => {
              event.currentTarget.focus();
              if (pinned === key) {
                setPinned(undefined);
                setHovered(undefined);
                setFocused(undefined);
              } else setPinned(key);
            }}>
            <span aria-hidden="true">{count === 1 ? "!" : count}</span>
          </button>
          {open && <div className="issue-tooltip" id={tooltipId} role="region" aria-label="Issue details" tabIndex={0}
            style={{ left: `clamp(0px, ${left} - 160px, max(0px, 100% - 320px))` }}>
            <ul>{group.issues.map((issue, index) => <li key={index}>
              <time dateTime={issue.at}>{issueTime.format(new Date(issue.at))}</time>
              <strong>{issue.title}</strong>
              {issue.detail && <p>{issue.detail.replace(/_/g, " ")}</p>}
            </li>)}</ul>
          </div>}
        </div>;
      })}
    </div>
  </div>;
}
