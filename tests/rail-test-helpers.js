const railKit = require('../public/assets/rail-controller.js');

class ClassList {
  constructor() { this.set = new Set(); }
  add(...names) { names.forEach((name) => this.set.add(name)); }
  remove(...names) { names.forEach((name) => this.set.delete(name)); }
  toggle(name, force) {
    const on = force === undefined ? !this.set.has(name) : !!force;
    if (on) this.set.add(name); else this.set.delete(name);
    return on;
  }
  contains(name) { return this.set.has(name); }
}

class FakeNode {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.attrs = {};
    this.classList = new ClassList();
    this.hidden = false;
    this.disabled = false;
    this.textContent = '';
  }
  get childElementCount() { return this.children.length; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  addEventListener(type, fn) { this['on' + type] = fn; }
  appendChild(child) {
    if (child.isFragment) this.children.push(...child.children);
    else this.children.push(child);
    return child;
  }
  replaceChildren(...children) {
    this.children = [];
    children.forEach((child) => this.appendChild(child));
  }
}

function makeHarness(options = {}) {
  const ids = {};
  const missing = new Set(options.missingIds || []);
  const el = (id) => {
    if (missing.has(id)) return null;
    return (ids[id] ||= new FakeNode('div'));
  };
  const document = {
    createElement: (tag) => new FakeNode(tag),
    createDocumentFragment: () => ({
      isFragment: true,
      children: [],
      appendChild(child) { this.children.push(child); return child; },
    }),
  };
  const teasers = [];
  const cards = [];
  const toasts = [];
  const state = { mode: 'movie', view: 'popular' };
  const controller = railKit.create({
    state,
    el,
    document,
    buildCard: (item) => { cards.push(item.id); return { card: item.id }; },
    buildTeaser: (item) => { teasers.push(item.id); return { teaser: item.id }; },
    t: (key) => 't:' + key,
    toast: (message, kind) => toasts.push([message, kind]),
  });
  return { controller, state, ids, el, teasers, cards, toasts };
}

const item = (id, type = 'movie') => ({
  id,
  media_type: type,
  title: 'Title ' + id,
  poster_path: '/p' + id + '.jpg',
});

module.exports = { makeHarness, item };
