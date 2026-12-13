const PINYIN = new Intl.Collator("zh-Hans-CN-u-co-pinyin", { numeric: true, sensitivity: "base" });
const DIGITS = "零一二三四五六七八九";
const UNITS = new Map([["十", 10], ["百", 100], ["千", 1000]]);
const NUMERAL = `[${DIGITS}〇两兩十百千万萬]+`;
const NUMERIC_TEXT = new RegExp(
  `(第\\s*)(${NUMERAL})(?=\\s*(?:章|节|節|单元|單元|部分|[大小]?题|[大小]?題))`
  + `|(?<![\\p{L}\\p{N}])([qQ第]\\s*)?(${NUMERAL})(?![\\p{L}\\p{N}])`, "gu",
);

function smallChineseNumber(text: string): number | null {
  if (/^[零一二三四五六七八九]+$/.test(text)) {
    return Number(Array.from(text, character => DIGITS.indexOf(character)).join(""));
  }
  let total = 0;
  let digit: number | null = null;
  let previousUnit = 10000;
  for (const character of text) {
    const unit = UNITS.get(character);
    if (unit !== undefined) {
      if (unit >= previousUnit || digit === 0 || (digit === null && !(unit === 10 && total === 0))) return null;
      total += (digit ?? 1) * unit;
      digit = null;
      previousUnit = unit;
    } else {
      if (digit !== null && digit !== 0) return null;
      digit = DIGITS.indexOf(character);
    }
  }
  return total + (digit ?? 0);
}

/** Ordinary words containing numeral characters (e.g. 三角函数 or 张三) stay intact. */
export function chineseNumberSortKey(value: string): string {
  return value.replace(NUMERIC_TEXT, (matched, ordinal, ordinalNumber, prefix, standalone) => {
    const text = (ordinalNumber ?? standalone).replace(/〇/g, "零").replace(/[两兩]/g, "二");
    const parts = text.split(/[万萬]/);
    const first = smallChineseNumber(parts[0]);
    if (first === null || parts.length > 2 || !parts[0]) return matched;
    const rest = parts.length === 2 ? smallChineseNumber(parts[1]) : 0;
    if (rest === null) return matched;
    return (ordinal ?? prefix ?? "") + (parts.length === 2 ? first * 10000 + rest : first);
  });
}

export function compareText(a: string, b: string): number {
  return PINYIN.compare(a, b);
}

export function compareStudentIds(a: string, b: string): number {
  return compareText(a, b) || (a < b ? -1 : Number(a > b));
}

/** Keep absent values last in either direction; never coerce them to zero. */
export function compareValues(a: string | number | null | undefined, b: string | number | null | undefined, direction: "asc" | "desc" = "asc"): number {
  const absent = (value: typeof a) => value == null || (typeof value === "number" && !Number.isFinite(value));
  if (absent(a) || absent(b)) return Number(absent(a)) - Number(absent(b));
  const compared = typeof a === "number" && typeof b === "number"
    ? a - b
    : compareText(chineseNumberSortKey(String(a)), chineseNumberSortKey(String(b)));
  return direction === "asc" ? compared : -compared;
}
