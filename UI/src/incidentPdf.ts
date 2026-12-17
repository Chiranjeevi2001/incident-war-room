import { PDFDocument, StandardFonts, rgb } from "pdf-lib";
import type { Result } from "./ChatEvidence";
import { timelineSummary, type Source } from "./incidentEvidence";
import type { Room } from "./sessionNavigation";

export async function incidentPdf(
  room: Room,
  version: number,
  turns: Result[],
  records: Source[],
) {
  const pdf = await PDFDocument.create();
  pdf.setTitle(room.id + " · Incident report · Version " + version);
  pdf.setAuthor("PayLoom");
  const [regular, bold] = await Promise.all(
    [StandardFonts.Helvetica, StandardFonts.HelveticaBold].map((name) =>
      pdf.embedFont(name),
    ),
  );
  const ink = rgb(0.12, 0.16, 0.21),
    muted = rgb(0.3, 0.36, 0.42),
    blue = rgb(0.2, 0.37, 0.59),
    line = rgb(0.86, 0.89, 0.91);
  const width = 595,
    height = 842,
    left = 44,
    right = width - left;
  let page = pdf.addPage([width, height]),
    y = 0;
  const text = (
    s: string,
    x: number,
    top: number,
    size = 10,
    font = regular,
    color = ink,
  ) => page.drawText(s, { x, y: height - top - size, font, size, color });
  const rule = (top: number) =>
    page.drawRectangle({
      x: left,
      y: height - top,
      width: right - left,
      height: 1,
      color: line,
    });
  function header() {
    for (let i = 0; i < 4; i++)
      page.drawLine({
        start: { x: left + i * 4, y: height - 44 },
        end: { x: left + i * 4 + 6, y: height - 34 },
        thickness: 1.7,
        color: blue,
      });
    text("PayLoom", left + 26, 31, 12, bold);
    text(room.id + "    /    Version " + version, 405, 33, 10, bold, blue);
    rule(58);
    y = 76;
  }
  function ensure(n: number) {
    if (y + n <= 775) return;
    page = pdf.addPage([width, height]);
    header();
  }
  const supported = new Set(regular.getCharacterSet());
  async function paragraph(
    input: string,
    size = 10.5,
    font = regular,
    color = muted,
  ) {
    const s = input.replace(/[\u0000-\u001f\u007f]/g, " ").trim();
    if (!s) return;
    const fallback = Array.from(s).some(
      (ch) => !supported.has(ch.codePointAt(0)!),
    );
    const canvas = fallback ? document.createElement("canvas") : null;
    const ctx = canvas?.getContext("2d");
    if (canvas && ctx) {
      canvas.width = (right - left) * 3;
      canvas.height = (size + 7) * 3;
      ctx.scale(3, 3);
      ctx.font = size + "px sans-serif";
      ctx.fillStyle = "#202831";
    }
    const measure = (v: string) =>
      ctx ? ctx.measureText(v).width : font.widthOfTextAtSize(v, size);
    async function draw(v: string) {
      ensure(size + 7);
      if (ctx && canvas) {
        ctx.clearRect(0, 0, right - left, size + 7);
        ctx.fillText(v, 0, size + 1);
        const image = await pdf.embedPng(canvas.toDataURL());
        page.drawImage(image, {
          x: left,
          y: height - y - size - 7,
          width: right - left,
          height: size + 7,
        });
      } else text(v, left, y, size, font, color);
      y += size + 5;
    }
    let row = "";
    for (const word of s.split(/\s+/)) {
      const next = row ? row + " " + word : word;
      if (measure(next) <= right - left) {
        row = next;
        continue;
      }
      if (row) await draw(row);
      row = "";
      for (const ch of word) {
        if (measure(row + ch) > right - left) {
          await draw(row);
          row = "";
        }
        row += ch;
      }
    }
    if (row) await draw(row);
    y += 3;
  }
  // The report API returns all turns through this version, including follow-ups.
  const completed = turns.filter((t) => t.status === "completed");
  const findings = new Map<string, Result>();
  const reviews = new Map<string, string>();
  for (const turn of completed) {
    if (turn.review) reviews.set(turn.review.turn_id, turn.answer);
    const summary = turn.hypotheses?.[0]?.summary;
    if (summary || turn.proposal) findings.set(summary || turn.proposal!.id, turn);
  }
  const period = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Kolkata", day: "numeric", month: "short", year: "numeric",
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });
  const day = new Intl.DateTimeFormat("en-GB", { timeZone: "Asia/Kolkata" });
  const range = records.length
    ? [...new Set([records[0], records[records.length - 1]].map(
        (r) => period.format(new Date(r.timestamp)),
      ))].join(" – ") + " IST"
    : room.window_label;
  async function section(title: string) {
    ensure(96);
    y += 14;
    rule(y);
    y += 13;
    await paragraph(title, 14, bold, ink);
    y += 4;
  }

  header();
  await paragraph("Incident summary", 23, bold, ink);
  await paragraph(range + "   /   " + records.length + " source lines reviewed", 10, regular, blue);
  await section("Findings");
  const investigations = [...findings.values()];
  for (const t of investigations) {
    const summary = t.hypotheses?.[0]?.summary;
    if (summary) await paragraph(summary, 11.5, regular, ink);
  }
  if (!investigations.some((t) => t.hypotheses?.[0]?.summary)) {
    const last = completed.filter((t) => t.timeline.length).pop();
    const brief = last?.answer.split("\n\n")[0]
      .replace(/^### .*\n/, "").replace(/\s*\[E\d+\]|\*\*|^- /gm, "").trim();
    await paragraph(brief || "No cause was established from the available evidence.");
  }

  const steps = timelineSummary(records);
  if (steps.length) {
    const stamp = new Intl.DateTimeFormat("en-GB", {
      timeZone: "Asia/Kolkata", hourCycle: "h23",
      hour: "2-digit", minute: "2-digit", second: "2-digit",
      ...(day.format(new Date(records[0].timestamp)) !== day.format(new Date(records[records.length - 1].timestamp))
        ? { day: "2-digit", month: "short" } : {}),
    });
    ensure(54 + steps.length * 20);
    await section("Timeline highlights   /   IST");
    for (const step of steps) {
      text(stamp.format(new Date(step.timestamp)), left, y, 10, bold, blue);
      text(step.label, left + 100, y, 10.5);
      text(step.service, left + 407, y, 10, regular, muted);
      y += 20;
    }
  }

  const metrics = new Map<string, Source>();
  for (const record of records) {
    const { fields } = record;
    if (typeof fields.observed_pct === "number" && typeof fields.baseline_pct === "number") {
      const name = fields.event === "payment_success_rate" ? "Payment success"
        : fields.event === "gateway_504_spike" ? "Gateway timeouts (HTTP 504)"
        : record.service + " rate";
      metrics.set(name, record);
    }
  }
  if (metrics.size) {
    await section("Customer impact");
    text("Metric", left, y, 10, bold, muted);
    text("Baseline", left + 285, y, 10, bold, muted);
    text("Observed", left + 399, y, 10, bold, muted);
    y += 21;
    for (const [name, { fields }] of metrics) {
      ensure(22);
      text(name, left, y, 11);
      text(fields.baseline_pct + "%", left + 285, y, 11);
      text(fields.observed_pct + "%", left + 399, y, 11, bold, blue);
      y += 22;
    }
  }

  const proposals = investigations.filter((t) => t.proposal);
  await section(proposals.length > 1 ? "Suggested runbooks" : "Suggested runbook");
  if (!proposals.length) await paragraph("No runbook was suggested for this evidence.");
  for (const t of proposals) {
    const book = t.proposal!;
    ensure(90);
    await paragraph(book.id + "   /   " + book.title, 12, bold, blue);
    await paragraph(book.service + "   /   " + book.risk.toUpperCase() + " RISK", 9, bold);
    y += 3;
    await paragraph(book.reason, 11, regular, ink);
    await paragraph(reviews.get(t.id) || "No engineer decision recorded for this recommendation.", 10);
    y += 7;
  }
  const pages = pdf.getPages();
  pages.forEach((p, i) => {
    page = p;
    rule(792);
    text(
      "PayLoom   /   " + room.id + "   /   " + room.dataset_label,
      left,
      804,
      8,
      regular,
      muted,
    );
    text(i + 1 + "  /  " + pages.length, right - 42, 804, 9, bold, muted);
  });
  return pdf.save();
}
