'use strict';
// Turns a schedule copied from the tournament page (one value per line) into
// one compact line per match. Court and scores are optional. Unrecognised
// text falls back to plain cleaning.
const TIME = /^(\d{1,2}):(\d{2})\s*([AP]M)$/i;
const DATE = /^[A-Z][a-z]{2} \d{1,2}, \d{4}$/;

export function cleanLines(raw) {
  return raw.replace(/\r/g, '').split('\n')
    .map(line => line.replace(/[\u0000-\u001f ]+/g, ' ').replace(/ {2,}/g, ' ').trim()).filter(Boolean);
}

function hour24(match) {
  let h = Number(match[1]) % 12;
  if (match[3].toUpperCase() === 'PM') h += 12;
  return `${String(h).padStart(2, '0')}:${match[2]}`;
}

const team = line => line.replace(/[A-Z]{3}$/, '').trim() || line;

function format(block) {
  const court = block.lines.find(line => /^#\d+/.test(line));
  const scores = block.lines.filter(line => /^\d+$/.test(line));
  const texts = block.lines.filter(line => line !== court && !/^\d+$/.test(line));
  const [a = '?', b = '?'] = texts;
  const phase = texts.slice(3).join(' ');
  const parts = [block.time];
  if (court) parts.push('T' + Number(court.match(/\d+/)[0]));
  parts.push(team(a), scores.length >= 2 ? `${scores[0]}-${scores[1]}` : '–', team(b));
  return parts.join(' ') + (phase ? ' · ' + phase : '');
}

export function formatSchedule(raw) {
  const lines = cleanLines(raw);
  const blocks = [];
  let date = null, current = null;
  for (const line of lines) {
    const time = line.match(TIME);
    if (time) {current = {time: hour24(time), date, lines: []}; blocks.push(current);}
    else if (DATE.test(line)) {date = line; current = null;}
    else if (current) current.lines.push(line);
  }
  if (!blocks.length) return lines.join('\n');
  const dates = new Set(blocks.map(block => block.date));
  const out = [];
  let shown = null;
  for (const block of blocks) {
    if (dates.size > 1 && block.date !== shown) {out.push(block.date || ''); shown = block.date;}
    out.push(format(block));
  }
  return out.filter(Boolean).join('\n');
}
