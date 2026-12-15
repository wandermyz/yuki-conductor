/** The little of mdast this plugin touches. */
interface Node {
  type: string;
  value?: string;
  children?: Node[];
}

/** Splits `text` nodes at their newlines, with a `break` node between the parts. */
function splitText(parent: Node): void {
  const children = parent.children;
  if (!children) return;
  const out: Node[] = [];
  for (const child of children) {
    if (child.type === "text" && child.value && /[\r\n]/.test(child.value)) {
      child.value.split(/\r?\n|\r/).forEach((part, i) => {
        if (i > 0) out.push({ type: "break" });
        if (part) out.push({ type: "text", value: part });
      });
    } else {
      splitText(child);
      out.push(child);
    }
  }
  parent.children = out;
}

/**
 * A remark plugin rendering a single newline as a line break, like Obsidian,
 * instead of joining the lines into one as CommonMark does. Code keeps its
 * newlines untouched: code blocks and spans are `code` / `inlineCode` nodes,
 * never `text`. Equivalent to remark-breaks, without the dependency.
 */
export default function remarkSoftBreaks() {
  return (tree: Node) => splitText(tree);
}
