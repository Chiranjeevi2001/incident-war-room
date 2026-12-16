"""Render a self-contained incident report from authorized investigation data."""
from datetime import datetime, timezone
from html import escape
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from syntheticDataGenerator.payloom.json_logs import _redact_text


def render_report(turn, events, followups):
    state = turn['state']
    report = state['report']
    buffer = BytesIO()
    document = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=20*mm, rightMargin=20*mm,
                                 topMargin=22*mm, bottomMargin=20*mm, title='PayLoom incident report')
    base = getSampleStyleSheet()
    styles = {
        'title': ParagraphStyle('PayLoomTitle', parent=base['Title'], fontName='Helvetica-Bold', fontSize=24, leading=29, textColor=colors.HexColor('#173f36'), alignment=0, spaceAfter=10),
        'heading': ParagraphStyle('PayLoomHeading', parent=base['Heading2'], fontSize=12, leading=16, textColor=colors.HexColor('#235b4e'), spaceBefore=15, spaceAfter=6, keepWithNext=False),
        'body': ParagraphStyle('PayLoomBody', parent=base['BodyText'], fontSize=9, leading=14, spaceAfter=7, splitLongWords=True),
        'small': ParagraphStyle('PayLoomSmall', parent=base['BodyText'], fontSize=8, leading=11, spaceAfter=5, splitLongWords=True),
        'right': ParagraphStyle('PayLoomRight', parent=base['BodyText'], fontSize=8, leading=11, alignment=TA_RIGHT),
    }
    def clean(value):
        return escape(_redact_text(str(value if value is not None else 'Unavailable'))).replace('\n', '<br/>')
    def paragraph(value, style='body'):
        return Paragraph(clean(value), styles[style])
    def timestamp(value):
        try:
            value = datetime.fromisoformat(value.replace('Z', '+00:00')) if isinstance(value, str) else value
            offset = value.strftime('%z')
            fraction = f'.{value.microsecond:06d}' if value.microsecond else ''
            return value.strftime('%d %b %Y %Hh%Mm%S') + fraction + 's UTC' + (offset[:3] + 'h' + offset[3:] + 'm' if offset else '')
        except (AttributeError, ValueError):
            return 'Unavailable'
    def section(title):
        story.append(Paragraph(escape(title), styles['heading']))
    def footer(canvas, doc):
        canvas.saveState()
        canvas.setStrokeColor(colors.HexColor('#c4d6ce'))
        canvas.line(20*mm, 15*mm, A4[0]-20*mm, 15*mm)
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(colors.HexColor('#587169'))
        canvas.drawString(20*mm, 10*mm, 'PAYLOOM  |  INCIDENT REPORT')
        canvas.drawRightString(A4[0]-20*mm, 10*mm, f'Page {doc.page}')
        canvas.restoreState()
    review = state.get('report_review') or {}
    status = review.get('decision', 'draft').replace('_', ' ')
    generated = timestamp(datetime.now(timezone.utc))
    story = [Paragraph('PAYLOOM', styles['small']), Paragraph('Incident report', styles['title']),
             paragraph(f'Status: {status}   |   Generated: {generated}', 'small'),
             paragraph(f"Report ID: {state.get('report_id') or 'Unavailable'}", 'small'),
             HRFlowable(width='100%', thickness=1, color=colors.HexColor('#b8cec4'))]
    section('Investigation')
    story.append(paragraph(turn['request'].get('question', 'Unavailable')))
    plan = state.get('retrieval_plan') or {}
    window = plan.get('window') or {}
    story.append(paragraph('Services: ' + ', '.join(plan.get('services') or []) +
                           ' | Window: ' + timestamp(window.get('start')) + ' to ' + timestamp(window.get('end')), 'small'))
    section('Executive summary')
    story.append(paragraph(report.get('text', 'Unavailable')))
    by_id = {event.event_id: event for event in events}
    cited = [event_id for event_id in report.get('cited_event_ids', []) if event_id in by_id]
    if cited:
        links = '  '.join(f'<link href="#source{i}">Source {i}</link>' for i in range(1, len(cited)+1))
        story.append(Paragraph(links, styles['small']))
    hypotheses = state.get('hypotheses') or []
    if hypotheses:
        section('Findings and uncertainty')
        for item in hypotheses:
            story.append(paragraph(item.get('summary', 'Unavailable')))
            for unknown in item.get('unknowns') or []:
                story.append(paragraph('Unknown: ' + unknown, 'small'))
        skeptic = state.get('skeptic_review') or {}
        if skeptic.get('reason'):
            story.append(paragraph('Review: ' + skeptic['reason'], 'small'))
    section('Evidence timeline')
    if events:
        rows = [[paragraph('Time and service', 'small'), paragraph('Observation', 'small')]]
        for event in sorted(events, key=lambda item: (item.timestamp, item.event_id)):
            rows.append([paragraph(f'{timestamp(event.timestamp)}\n{event.service}', 'small'), paragraph(event.message, 'small')])
        table = Table(rows, colWidths=[55*mm, 115*mm], repeatRows=1, splitInRow=1, hAlign='LEFT')
        table.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#eaf2ee')),('VALIGN',(0,0),(-1,-1),'TOP'),('LINEBELOW',(0,0),(-1,0),0.5,colors.HexColor('#b8cec4')),('BOTTOMPADDING',(0,0),(-1,-1),5),('TOPPADDING',(0,0),(-1,-1),5)]))
        story.append(table)
    else:
        story.append(paragraph('No source records are available for this report.'))
    section('Coverage and limitations')
    story.append(paragraph('Coverage: ' + str(state.get('coverage') or 'unknown')))
    for warning in state.get('retrieval_warnings') or []:
        story.append(paragraph(warning))
    runbook = state.get('runbook') or {}
    review_decision = state.get('review') or {}
    section('Recommended action and review')
    story.append(paragraph('Recommendation: ' + str(runbook.get('title') or runbook.get('id') or 'No applicable runbook recorded')))
    for step in runbook.get('steps') or []:
        story.append(paragraph(str(step)))
    story.append(paragraph('Human decision: ' + str(review_decision.get('decision') or 'No decision recorded')))
    story.append(paragraph('Execution: no execution outcome is recorded.'))
    if review.get('support_verification'):
        story.append(paragraph('Report edits: ' + review['support_verification'].replace('_', ' ')))
    if followups:
        section('Follow-up outcomes')
        for followup in followups:
            story.append(paragraph('Question: ' + followup['request'].get('question', 'Unavailable')))
            story.append(paragraph((followup['state'].get('report') or {}).get('text', 'No completed answer recorded')))
    section('Sources')
    if not cited:
        story.append(paragraph('No source citations were recorded.'))
    for i, event_id in enumerate(cited, 1):
        event = by_id[event_id]
        ref = event.source_ref or {}
        label = f"Source {i} | {event.service} | {timestamp(event.timestamp)} | {ref.get('object_key', 'Source unavailable')} | line {ref.get('line_number', 'unavailable')}"
        story.append(Paragraph(f'<a name="source{i}"/>' + clean(label), styles['small']))
    document.build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()
