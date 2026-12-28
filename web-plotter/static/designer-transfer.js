export const CAD_PARTS_TYPE = "application/x-plotter-cad-parts";
export const CAD_CLIPBOARD_PREFIX = "LaroccaCAD/";

// Keep geometry in the application. Only the reference goes to the system clipboard.
let clipboard = null;
let channel;

function clipboardChannel() {
  if (!channel && typeof BroadcastChannel === "function") {
    channel = new BroadcastChannel("plotter.cad.clipboard");
    channel.onmessage = ({ data }) => {
      if (clipboard && data?.request === clipboard.token) channel.postMessage({ clipboard });
    };
  }
  return channel;
}

export function copyCadSelection(source, id) {
  clipboard = { ...structuredClone(source), token: CAD_CLIPBOARD_PREFIX + id };
  clipboardChannel();
  return clipboard.token;
}

export function readCadSelection(token = clipboard?.token) {
  if (!token || token === clipboard?.token) return clipboard;
  const bus = clipboardChannel();
  if (!bus) return null;
  return new Promise(resolve => {
    const finish = value => {
      clearTimeout(timeout);
      bus.removeEventListener("message", receive);
      resolve(value);
    };
    const receive = ({ data }) => {
      if (data?.clipboard?.token === token) finish(data.clipboard);
    };
    const timeout = setTimeout(() => finish(null), 1500);
    bus.addEventListener("message", receive);
    bus.postMessage({ request: token });
  });
}

export async function registryCadParts(ids, find, load) {
  if (!Array.isArray(ids) || !ids.length || ids.some(id => !["kit", "part"].includes(find(id)?.kind))) {
    throw new Error("Перетащите деталь или комплект из реестра.");
  }
  const quantities = new Map();
  for (const id of new Set(ids)) {
    const members = find(id).kind === "kit" ? (await load(id)).members : [{ id, quantity: 1 }];
    if (!members?.length) throw new Error("В комплекте нет деталей.");
    for (const member of members) {
      if (find(member.id)?.kind !== "part" || !Number.isSafeInteger(member.quantity) || member.quantity < 1) {
        throw new Error("Проверьте состав комплекта. Не удалось получить одну из деталей.");
      }
      quantities.set(member.id, (quantities.get(member.id) || 0) + member.quantity);
    }
  }
  const batches = [];
  for (const [id, quantity] of quantities) {
    const { entities, kind } = await load(id);
    if (kind !== "part" || !entities?.length) throw new Error("У детали нет доступного чертежа.");
    batches.push({ entities, quantity, part: true });
  }
  return batches;
}

// CAD coordinates grow upwards. Preserve the original origin for the first file.
export function insertionOffsets(batches, existing, side, target) {
  const gap = 20;
  const count = batches.reduce((n, batch) => n + batch.quantity, 0);
  if (!target && !existing && count === 1) return [[0, 0]];
  const columns = Math.ceil(Math.sqrt(count));
  const offsets = [];
  let x = 0, y = 0, rowHeight = 0, width = 0;
  for (const { bounds: [left, bottom, right, top], quantity } of batches) {
    for (let i = 0; i < quantity; i++) {
      if (offsets.length && offsets.length % columns === 0) {
        y += rowHeight + gap;
        x = rowHeight = 0;
      }
      offsets.push([x - left, y - bottom]);
      x += right - left;
      width = Math.max(width, x);
      rowHeight = Math.max(rowHeight, top - bottom);
      x += gap;
    }
  }
  const height = y + rowHeight;
  const [left, bottom, right, top] = existing ?? [0, 0, 0, 0];
  const origin = target ? [target[0] - width / 2, target[1] - height / 2]
    : !existing ? [0, 0]
    : side === "above" ? [left, top + gap]
    : side === "below" ? [left, bottom - gap - height]
    : side === "left" ? [left - gap - width, bottom]
    : [right + gap, bottom];
  return offsets.map(([dx, dy]) => [dx + origin[0], dy + origin[1]]);
}
