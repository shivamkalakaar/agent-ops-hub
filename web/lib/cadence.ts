// Posting cadence: three posts a week, on weekday mornings, never two within a day.
// Posts close together compete for the same readers, and when each one gets less engagement LinkedIn shows the next
// one to fewer people. The LinkedIn agent drafts on Sun, Tue and Thu (.github/workflows/weekly.yml) so a draft is
// ready the evening before each slot.

export const POST_DAYS = [1, 3, 5];               // Mon, Wed, Fri, Pacific time
export const POST_TIME = { hour: 8, minute: 30 };  // 8:30 AM PT
export const PER_WEEK = 3;                         // posts per Mon–Sun week
export const MIN_GAP_H = 24;                       // warn when the last post went out less than this long ago
export const PLAN = "Mon, Wed and Fri at 8:30 AM PT";

const TZ = "America/Los_Angeles";
const HOUR = 3_600_000, DAY = 24 * HOUR;
const WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

/** When a post went live. A LinkedIn post id starts with its creation time in milliseconds (the id's top 41 bits),
 *  which is exact even for posts scheduled in LinkedIn; otherwise fall back to when it was marked live. */
export function postedAt(d: { linkedin_url?: string | null; published_at?: string | null }): Date | null {
  const id = d.linkedin_url?.match(/\d{19}/)?.[0];
  if (id) return new Date(Math.floor(Number(id) / 2 ** 22));  // float rounding is far below a millisecond here
  return d.published_at ? new Date(d.published_at) : null;
}

function pt(t: Date) {
  const p = Object.fromEntries(new Intl.DateTimeFormat("en-US", {
    timeZone: TZ, hourCycle: "h23", weekday: "short", year: "numeric", month: "numeric", day: "numeric", hour: "numeric", minute: "numeric",
  }).formatToParts(t).map((x) => [x.type, x.value]));
  return { y: +p.year, mo: +p.month, d: +p.day, h: +p.hour, mi: +p.minute, wd: WEEKDAYS.indexOf(p.weekday) };
}

/** The instant that reads hour:minute in Pacific time, on the Pacific calendar day of `t`. */
function ptAt(t: Date, hour: number, minute: number): Date {
  const { y, mo, d } = pt(t);
  const guess = Date.UTC(y, mo - 1, d, hour, minute);
  const p = pt(new Date(guess));
  return new Date(guess - (Date.UTC(p.y, p.mo - 1, p.d, p.h, p.mi) - guess));  // subtract the PT offset
}

/** The Monday (as a UTC day number) of the Pacific-time week `t` falls in. */
const weekOf = (t: Date) => { const p = pt(t); return Date.UTC(p.y, p.mo - 1, p.d - ((p.wd + 6) % 7)) / DAY; };

/** The next `n` posting slots: posting-day mornings at least MIN_GAP_H after every earlier post, in weeks with
 *  fewer than PER_WEEK posts. Each slot counts as taken for the ones after it, so queued posts get different slots.
 *  A slot that started under 2 hours ago still counts: that means "now is a good time". */
export function nextSlots(posted: Date[], now: Date, n: number): Date[] {
  const taken = [...posted];
  const slots: Date[] = [];
  const noon = ptAt(now, 12, 0);  // step from noon so daylight-saving changes never skip a day
  for (let k = 0; slots.length < n && k < 60; k++) {
    const slot = ptAt(new Date(noon.getTime() + k * DAY), POST_TIME.hour, POST_TIME.minute);
    if (!POST_DAYS.includes(pt(slot).wd) || slot.getTime() < now.getTime() - 2 * HOUR) continue;
    if (taken.some((t) => Math.abs(slot.getTime() - t.getTime()) < MIN_GAP_H * HOUR)) continue;
    if (taken.filter((t) => weekOf(t) === weekOf(slot)).length >= PER_WEEK) continue;
    slots.push(slot);
    taken.push(slot);
  }
  return slots;
}

/** Why posting right now would hurt reach, or null if it's fine. */
export function spacingWarning(posted: Date[], now: Date): string | null {
  const last = posted.length ? Math.max(...posted.map((t) => t.getTime())) : null;
  const h = last === null ? Infinity : (now.getTime() - last) / HOUR;
  if (h < MIN_GAP_H) {
    const ago = h < 1 ? `${Math.max(1, Math.round(h * 60))} minutes` : `${Math.round(h)} hour${Math.round(h) === 1 ? "" : "s"}`;
    return `Your last post went out ${ago} ago. Two posts this close compete for the same readers.`;
  }
  const thisWeek = posted.filter((t) => weekOf(t) === weekOf(now)).length;
  if (thisWeek >= PER_WEEK) return `You've already posted ${thisWeek} times this week. Another one spreads the same readers thinner.`;
  return null;
}

export const slotLabel = (t: Date) =>
  `${new Intl.DateTimeFormat("en-US", { timeZone: TZ, weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }).format(t)} PT`;

/** "Now" for a slot that has already started, otherwise its date and time. */
export const slotText = (t: Date, now: Date) => (t.getTime() <= now.getTime() ? "now" : slotLabel(t));
