// Runs the real "What's holding things up" code from the dashboard bundle under node.
// The bundle has no build step, so the text between the <wait-view> markers IS the source:
// it is evaluated here with a tiny React stand-in, never copied.
// Usage: node kanban_wait_probe.js <bundle> <case>   (JSON input on stdin, JSON result on stdout)
const fs = require("fs");

const src = fs.readFileSync(process.argv[2], "utf8");
const start = src.indexOf("// <wait-view>");
const end = src.indexOf("// </wait-view>");
if (start < 0 || end < 0) { console.error("wait-view markers not found"); process.exit(1); }
const region = src.slice(start, end);

const Fragment = Symbol("Fragment");
const h = (type, props, ...kids) => ({ type, props: props || {}, kids: kids.flat(Infinity) });

// Hooks: state is its initial value. `openAll` opens every collapsed group/card (useState(false)).
let options = {};
const useState = init => {
  let value = typeof init === "function" ? init() : init;
  if (value === false && options.openAll) value = true;
  if (value === "" && options.owner) value = options.owner;
  if (Array.isArray(value) && !value.length && options.statuses) value = options.statuses;
  return [value, () => {}];
};

const make = new Function(
  "React", "SDK", "h", "useState", "useEffect", "TaskDrawer", "BoardSwitcher", "matchMedia", "location",
  `${region}\nreturn { waitReach, waitChildren, buildWaitGroups, filterWaitCards, holdView, loadLive,
    groupText, waitingSentence, waitingShort, waitGroupInfo, WAIT_GROUPS, WaitSummary, WaitGroup, WaitCard };`,
);
const code = make(
  { Fragment }, {}, h, useState, () => {},
  props => h("div", null, props.children), () => null,
  () => ({ matches: true, addEventListener() {}, removeEventListener() {} }),
  { href: "http://host/kanban" },
);

// Everything a user could read: text nodes plus title and aria-label attributes.
function readable(node, out) {
  if (node === null || node === undefined || node === false || node === true) return out;
  if (typeof node === "string" || typeof node === "number") { out.push(String(node)); return out; }
  if (typeof node.type === "function") return readable(node.type({ ...node.props, children: node.kids }), out);
  for (const key of ["title", "aria-label", "placeholder"]) if (node.props[key]) out.push(String(node.props[key]));
  for (const kid of node.kids) readable(kid, out);
  return out;
}

const input = JSON.parse(fs.readFileSync(0, "utf8") || "{}");
options = input.options || {};
const wanted = process.argv[3];
const cases = {
  reach: () => Array.from(code.waitReach(input.starts, code.waitChildren(input.edges), input.cards)).sort(),
  groups: () => {
    const visible = code.filterWaitCards(Object.values(input.data.cards), options.owner || "", options.statuses || []);
    const { groups, reachOf } = code.buildWaitGroups(visible, input.data, input.live);
    return {
      groups: groups.map(g => ({ key: g.key, name: g.name, line: g.line, size: g.cards.length, others: g.others,
        ready: g.ready, ids: g.cards.map(c => c.id), text: code.groupText(g.name, g.cards.length, g.others) })),
      reach: Object.fromEntries(visible.map(c => [c.id, Array.from(reachOf(c.id)).sort()])),
    };
  },
  text: () => {
    const lines = readable(h(code.WaitSummary, { data: input.data, open() {}, selected: input.selected || null, live: input.live }), []);
    return lines;
  },
  sentences: () => input.numbers.map(n => [code.waitingSentence(n), code.waitingShort(n)]),
  groupText: () => input.rows.map(([name, size, others]) => code.groupText(name, size, others)),
  info: () => input.keys.map(k => code.waitGroupInfo(k)),
  table: () => code.WAIT_GROUPS,
  hold: () => code.holdView(input.card, input.live),
  live: async () => {
    const mode = input.mode;
    const fetchJSON = () => mode === "reject" ? Promise.reject(new Error("404")) : mode === "throw" ? (() => { throw new Error("x"); })() : Promise.resolve(input.value);
    return code.loadLive(fetchJSON, "/live");
  },
};
if (!cases[wanted]) { console.error("unknown case " + wanted); process.exit(1); }
Promise.resolve(cases[wanted]()).then(result => console.log(JSON.stringify(result)));
