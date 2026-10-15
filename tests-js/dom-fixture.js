// Tiny test-only DOM implementation for the checked-in sanitized fixture.
// Production parsing always receives Firefox's loaded DOM; this keeps Node
// tests dependency-free and makes the cross-runtime fixture portable.

class FixtureElement {
  constructor(tagName, attributes = {}) {
    this.nodeType = 1;
    this.tagName = tagName.toUpperCase();
    this.localName = tagName.toLowerCase();
    this.attributes = { ...attributes };
    this.children = [];
    this.childNodes = this.children;
    this.parentElement = null;
    this.parentNode = null;
    this.classList = {
      contains: (name) => this.className.split(/\s+/).filter(Boolean).includes(name),
    };
  }

  get id() {
    return this.getAttribute("id") || "";
  }

  get className() {
    return this.getAttribute("class") || "";
  }

  get textContent() {
    return this.children.map((child) => child.nodeType === 3 ? child.data : child.textContent).join("");
  }

  getAttribute(name) {
    const key = Object.keys(this.attributes).find((candidate) => candidate.toLowerCase() === name.toLowerCase());
    return key === undefined ? null : this.attributes[key];
  }

  hasAttribute(name) {
    return this.getAttribute(name) !== null;
  }

  appendChild(child) {
    child.parentElement = this;
    child.parentNode = this;
    this.children.push(child);
    return child;
  }

  closest(selector) {
    let current = this;
    while (current) {
      if (matchesSelector(current, selector)) return current;
      current = current.parentElement;
    }
    return null;
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }

  querySelectorAll(selector) {
    const selectors = selector.split(",").map((value) => value.trim()).filter(Boolean);
    const found = [];
    walkElements(this, (element) => {
      if (selectors.some((candidate) => matchesSelector(element, candidate))) found.push(element);
    });
    return found;
  }
}

class FixtureText {
  constructor(data) {
    this.nodeType = 3;
    this.data = data;
    this.parentElement = null;
    this.parentNode = null;
  }
}

class FixtureDocument extends FixtureElement {
  constructor() {
    super("document");
    this.location = { href: "https://desuarchive.org/mu/thread/900000001/" };
  }

  get title() {
    return this.querySelector("title")?.textContent || "";
  }
}

function walkElements(root, visit) {
  for (const child of root.children || []) {
    if (child.nodeType !== 1) continue;
    visit(child);
    walkElements(child, visit);
  }
}

function matchesSelector(element, selector) {
  if (selector === "*") return true;
  const tag = selector.match(/^^[a-z][a-z0-9-]*/i)?.[0];
  if (tag && element.localName !== tag.toLowerCase()) return false;
  for (const className of selector.matchAll(/\.([a-z0-9_-]+)/gi)) {
    if (!element.classList.contains(className[1])) return false;
  }
  for (const attr of selector.matchAll(/\[([a-z0-9_-]+)(?:([~|^$*]?=)["']?([^\]"']+)["']?)?\]/gi)) {
    const actual = element.getAttribute(attr[1]);
    if (actual === null) return false;
    if (!attr[2]) continue;
    const expected = attr[3];
    if (attr[2] === "=" && actual !== expected) return false;
    if (attr[2] === "^=" && !actual.startsWith(expected)) return false;
  }
  return true;
}

function parseFixtureHtml(html) {
  const document = new FixtureDocument();
  const stack = [document];
  const voidTags = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"]);
  const tokenPattern = /<!--[\s\S]*?-->|<![^>]*>|<\/?[^>]+>|[^<]+/g;
  for (const token of html.matchAll(tokenPattern)) {
    const value = token[0];
    if (value.startsWith("<!--") || value.startsWith("<!")) continue;
    if (value.startsWith("</")) {
      const closing = value.slice(2, -1).trim().toLowerCase();
      const index = stack.findLastIndex((element) => element.localName === closing);
      if (index > 0) stack.splice(index);
      continue;
    }
    if (!value.startsWith("<")) {
      stack.at(-1).appendChild(new FixtureText(value));
      continue;
    }
    const source = value.slice(1, value.endsWith("/>") ? -2 : -1).trim();
    const nameMatch = source.match(/^([^\s/>]+)/);
    if (!nameMatch) continue;
    const tagName = nameMatch[1].toLowerCase();
    const attrs = {};
    const attrSource = source.slice(nameMatch[0].length);
    const attrPattern = /([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g;
    for (const match of attrSource.matchAll(attrPattern)) {
      attrs[match[1]] = match[2] ?? match[3] ?? match[4] ?? "";
    }
    const element = stack.at(-1).appendChild(new FixtureElement(tagName, attrs));
    if (!voidTags.has(tagName) && !value.endsWith("/>") && tagName !== "br") stack.push(element);
  }
  return document;
}

module.exports = { FixtureDocument, parseFixtureHtml };
