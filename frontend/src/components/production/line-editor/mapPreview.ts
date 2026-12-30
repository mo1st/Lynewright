// The same work as _apply_map in line_engine.py, to show what a list step will keep.
import { asObject, isObject, plainPath, wholePath, type Json } from "./model";
import { sampleAt } from "./values";

const has = (value: unknown, path: string) => {
  const parts = path.split(".");
  const holder = parts.length > 1 ? sampleAt(value, parts.slice(0, -1)) : value;
  const last = parts[parts.length - 1];
  return Array.isArray(holder) ? /^\d+$/.test(last) && Number(last) < holder.length : isObject(holder) && Object.prototype.hasOwnProperty.call(holder, last);
};
const sameType = (left: unknown, right: unknown) => typeof left === typeof right && Array.isArray(left) === Array.isArray(right) && (left === null) === (right === null);
const equal = (left: unknown, right: unknown) => sameType(left, right) && JSON.stringify(left) === JSON.stringify(right);
const comparable = (left: unknown, right: unknown): left is number | string => (typeof left === "number" || typeof left === "string") && typeof left === typeof right;
const sortKey = (value: unknown): [number, string | number] => typeof value === "boolean" ? [0, Number(value)] : typeof value === "number" ? [1, value] : typeof value === "string" ? [2, value] : [3, JSON.stringify(value)];

export function applyMap(stage: Json, items: unknown[]): Json[] {
  let mapped = items.map((item, index) => Object.fromEntries(Object.entries(asObject(stage.fields)).map(([key, value]) => {
    const path = wholePath(value);
    if (path === null) return [key, value];
    const clean = plainPath(path);
    return [key, clean === "item" ? item : clean === "item_index" ? index : sampleAt(item, clean.split(".").slice(1)) ?? null];
  })) as Json);
  if (isObject(stage.where)) {
    const { path, op, value } = stage.where;
    mapped = mapped.filter((item) => {
      const field = String(path);
      const actual = sampleAt(item, field.split("."));
      if (op === "exists") return has(item, field);
      if (op === "=") return equal(actual ?? null, value);
      if (op === "!=") return !equal(actual ?? null, value);
      if (!comparable(actual, value)) return false;
      const wanted = value as typeof actual;
      return op === ">" ? actual > wanted : op === ">=" ? actual >= wanted : op === "<" ? actual < wanted : op === "<=" ? actual <= wanted : false;
    });
  }
  if (isObject(stage.sort)) {
    const { path, order } = stage.sort;
    const field = (item: Json) => sampleAt(item, String(path).split("."));
    const filled = mapped.filter((item) => field(item) != null);
    const direction = order === "desc" ? -1 : 1;
    filled.sort((left, right) => {
      const [leftGroup, leftKey] = sortKey(field(left));
      const [rightGroup, rightKey] = sortKey(field(right));
      return direction * (leftGroup - rightGroup || (leftKey < rightKey ? -1 : leftKey > rightKey ? 1 : 0));
    });
    mapped = [...filled, ...mapped.filter((item) => field(item) == null)];
  }
  return typeof stage.limit === "number" ? mapped.slice(0, stage.limit) : mapped;
}
