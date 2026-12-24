/* An in-memory FileSystemDirectoryHandle, for running folder.js under node.
 *
 * Only the surface folder.js uses, with the errors Chromium throws: a
 * NotFoundError for something absent, a TypeMismatchError for a file asked
 * for as a folder or the other way round, and a TypeError for a name the API
 * refuses. tests/e2e/folder.spec.js runs the same vectors against a real
 * browser filesystem (the origin private file system), so this fake is the
 * fast check, not the only one. */

const invalid = (name) =>
  typeof name !== "string" || !name || name === "." || name === ".." || /[/\\]/.test(name);

function notFound(name) {
  return new DOMException(`A requested file or directory could not be found: ${name}`, "NotFoundError");
}

function mismatch(name) {
  return new DOMException(`The path supplied exists, but was not an entry of requested type: ${name}`,
                          "TypeMismatchError");
}

class MemWritable extends WritableStream {
  constructor(file) {
    const chunks = [];
    super({
      write(c) { chunks.push(c); },
      // Like the real one: nothing is visible until close() swaps it in.
      close() { file.blob = new Blob(chunks); },
      abort() { chunks.length = 0; },
    });
  }

  async write(data) {
    const w = this.getWriter();
    try { await w.write(data); } finally { w.releaseLock(); }
  }
}

export class MemFile {
  constructor(name, blob = new Blob([])) {
    this.kind = "file";
    this.name = name;
    this.blob = blob;
  }

  async getFile() {
    if (this.gone) throw notFound(this.name);
    return new File([this.blob], this.name);
  }

  async createWritable() {
    if (this.gone) throw notFound(this.name);
    return new MemWritable(this);
  }

  async queryPermission() { return "granted"; }
}

export class MemDir {
  constructor(name = "device") {
    this.kind = "directory";
    this.name = name;
    this.kids = new Map();
  }

  async *entries() {
    if (this.gone) throw notFound(this.name);
    // A snapshot, so removing while iterating behaves.
    for (const [k, v] of [...this.kids]) yield [k, v];
  }

  async *keys() {
    if (this.gone) throw notFound(this.name);
    for (const k of [...this.kids.keys()]) yield k;
  }

  async getDirectoryHandle(name, { create = false } = {}) {
    if (this.gone) throw notFound(this.name);
    if (invalid(name)) throw new TypeError(`Name is not allowed: ${name}`);
    const got = this.kids.get(name);
    if (got) {
      if (got.kind !== "directory") throw mismatch(name);
      return got;
    }
    if (!create) throw notFound(name);
    const d = new MemDir(name);
    this.kids.set(name, d);
    return d;
  }

  async getFileHandle(name, { create = false } = {}) {
    if (this.gone) throw notFound(this.name);
    if (invalid(name)) throw new TypeError(`Name is not allowed: ${name}`);
    const got = this.kids.get(name);
    if (got) {
      if (got.kind !== "file") throw mismatch(name);
      return got;
    }
    if (!create) throw notFound(name);
    const f = new MemFile(name);
    this.kids.set(name, f);
    return f;
  }

  async removeEntry(name, { recursive = false } = {}) {
    if (this.gone) throw notFound(this.name);
    if (invalid(name)) throw new TypeError(`Name is not allowed: ${name}`);
    const got = this.kids.get(name);
    if (!got) throw notFound(name);
    if (got.kind === "directory" && got.kids.size && !recursive) {
      throw new DOMException("The directory is not empty", "InvalidModificationError");
    }
    this.kids.delete(name);
  }

  async queryPermission() { return "granted"; }
}

/** Pull the player out: every handle into it now fails as Chrome's do once
 *  the drive is gone - NotFoundError, whatever is asked. */
export function unplug(dir) {
  dir.gone = true;
  if (dir.kids) for (const k of dir.kids.values()) unplug(k);
}

/** Lay a parity fixture's tree out: {"a/b.mp3": base64 | null (a folder)}. */
export async function buildTree(dir, tree) {
  for (const rel of Object.keys(tree).sort()) {
    const parts = rel.split("/");
    let d = dir;
    const last = tree[rel] === null ? parts.length : parts.length - 1;
    for (const p of parts.slice(0, last)) d = await d.getDirectoryHandle(p, { create: true });
    if (tree[rel] !== null) {
      const f = await d.getFileHandle(parts[parts.length - 1], { create: true });
      f.blob = new Blob([Buffer.from(tree[rel], "base64")]);
    }
  }
}

/* A folder that opens a name by another spelling of it, keeping the one it
   was made with: `fold` says which spellings are the same. NFC is APFS, and
   Chrome's folder access on a Mac, where "й" composed opens a file listed
   decomposed; a case fold is FAT and exFAT. */
class FoldMap extends Map {
  constructor(fold) { super(); this.fold = fold; }
  key(k) {
    if (super.has(k)) return k;
    for (const x of super.keys()) if (this.fold(x) === this.fold(k)) return x;
    return k;
  }
  get(k) { return super.get(this.key(k)); }
  has(k) { return super.has(this.key(k)); }
  delete(k) { return super.delete(this.key(k)); }
  set(k, v) { return super.set(this.key(k), v); }
}

/** A FoldDir's `fold` for FAT, exFAT and a Mac's own disks: the Unicode
 *  form and letter case both, as folder.js's foldName. */
export const caseBlind = (s) => s.normalize("NFC").toLowerCase();

export class FoldDir extends MemDir {
  constructor(name = "device", fold = (s) => s.normalize("NFC")) {
    super(name);
    this.fold = fold;
    this.kids = new FoldMap(fold);
  }

  async getDirectoryHandle(name, o = {}) {
    if (o.create && !this.kids.has(name)) this.kids.set(name, new FoldDir(name, this.fold));
    return super.getDirectoryHandle(name, o);
  }
}
