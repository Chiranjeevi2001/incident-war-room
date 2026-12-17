import { useState, useRef, useEffect, useLayoutEffect } from "react";
import type { Profile } from "./sessionNavigation";
import { Icon, Weave, type Glyph } from "./Visuals";

const prompts: [string, Glyph][] = [
  ["Why did payments fail around 2 a.m.?", "wave"],
  ["Show the impact of the outage on customers.", "bars"],
  ["Trace a failed checkout across services.", "branch"],
];
const glyph = (m: Profile) =>
  m.id === "auto" ? "boxes" : m.id === "evidence-only" ? "file" : "crosshair";

type Props = {
  profiles: Profile[];
  model: string;
  choose: (id: string) => void;
  focus?: string;
  clear: () => void;
  disabled: boolean;
  landing: boolean;
  send: (q: string) => void;
  draft: string;
  edit: (s: string) => void;
};

export function Composer({
  profiles,
  model,
  choose,
  focus,
  clear,
  disabled,
  landing,
  send,
  draft,
  edit,
}: Props) {
  const field = useRef<HTMLTextAreaElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const picker = useRef<HTMLButtonElement>(null);
  const [open, toggle] = useState(false);
  const selected = profiles.find((p) => p.id === model);
  useLayoutEffect(() => {
    const input = field.current!;
    input.style.height = "auto";
    input.style.height = input.scrollHeight + "px";
  }, [draft, landing]);
  useEffect(() => {
    if (!open) return;
    const panel = menu.current!;
    const r = picker.current!.getBoundingClientRect();
    const below = r.top < 315 && innerHeight - r.bottom > r.top;
    panel.classList.toggle("below", below);
    panel.style.maxHeight =
      Math.max(116, (below ? innerHeight - r.bottom : r.top) - 22) + "px";
    panel
      .querySelector<HTMLButtonElement>("[aria-pressed=true]")
      ?.focus({ preventScroll: true });
    const outside = (e: Event) => {
      if (!panel.parentElement?.contains(e.target as Node)) toggle(false);
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("focusin", outside);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("focusin", outside);
    };
  }, [open]);
  return (
    <div id="home">
      <div id="intro">
        <Weave />
        <h1>
          <label htmlFor="question">What are we investigating?</label>
        </h1>
      </div>
      <form
        id="composer"
        onSubmit={(e) => {
          e.preventDefault();
          if (!disabled) send(draft);
        }}
      >
        <div id="pin">
          {focus && (
            <div className="pin">
              <Icon name="pin" />
              Trace <code>{focus}</code>
              <button
                className="icon"
                aria-label="Clear trace"
                type="button"
                onClick={clear}
              >
                <Icon name="close" />
              </button>
            </div>
          )}
        </div>
        <textarea
          id="question"
          aria-label="Message PayLoom"
          placeholder={
            landing
              ? "Ask about a service, error, or incident…"
              : "Ask a follow-up…"
          }
          rows={1}
          maxLength={2000}
          required
          ref={field}
          value={draft}
          onChange={(e) => edit(e.target.value)}
          onKeyDown={(e) => {
            if (
              e.key === "Enter" &&
              !e.shiftKey &&
              !e.nativeEvent.isComposing
            ) {
              e.preventDefault();
              if (!disabled) send(draft);
            }
          }}
        />
        <div className="composeFoot">
          <div className="modelControl">
            <button
              id="modelPicker"
              className="context"
              ref={picker}
              type="button"
              aria-expanded={open}
              aria-label={
                "Select model, currently " + (selected?.label || "loading")
              }
              disabled={!selected}
              onClick={() => toggle(!open)}
            >
              <Icon name={selected ? glyph(selected) : "boxes"} />
              {selected?.label || "Connecting…"}
              <Icon name="down" />
            </button>
            {open && (
              <div
                ref={menu}
                id="modelMenu"
                role="group"
                aria-label="Choose a model"
                onKeyDown={(e) => {
                  if (e.key === "Escape") {
                    toggle(false);
                    picker.current?.focus();
                    return;
                  }
                  if (!["ArrowUp", "ArrowDown", "Home", "End"].includes(e.key))
                    return;
                  e.preventDefault();
                  const items = Array.from(
                    e.currentTarget.querySelectorAll("button:enabled"),
                  ) as HTMLButtonElement[];
                  const n =
                    items.indexOf(document.activeElement as HTMLButtonElement) +
                    (e.key === "ArrowUp" ? -1 : 1);
                  items[
                    e.key === "Home"
                      ? 0
                      : e.key === "End"
                        ? items.length - 1
                        : (n + items.length) % items.length
                  ]?.focus();
                }}
              >
                <div className="modelHeading">Select model</div>
                {profiles.map((p) => (
                  <button
                    key={p.id}
                    className="modelChoice"
                    type="button"
                    disabled={!p.available}
                    aria-pressed={p.id === model}
                    onClick={() => {
                      choose(p.id);
                      toggle(false);
                      field.current?.focus();
                    }}
                  >
                    <Icon name={glyph(p)} />
                    <span>
                      <b>{p.label}</b>
                      <small>{p.detail}</small>
                    </span>
                    {p.id === model && <Icon name="check" />}
                  </button>
                ))}
              </div>
            )}
          </div>
          <button
            id="send"
            type="submit"
            aria-label="Send message"
            disabled={disabled || !draft.trim()}
          >
            <Icon name="send" />
          </button>
        </div>
      </form>
      <div id="suggestions">
        {prompts.map(([q, g]) => (
          <button
            className="starter"
            key={q}
            disabled={disabled}
            onClick={() => send(q)}
          >
            <Icon name={g} />
            {q}
            <Icon name="return" />
          </button>
        ))}
      </div>
    </div>
  );
}
