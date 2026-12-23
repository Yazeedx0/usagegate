import { fitLine, setsByLetter } from './fit';

/** Refits a server-rendered <Press> line to a pixel width. */
export function pressLine(line: HTMLElement, pixels: number, fontSize: number): void {
  if (line.classList.contains('whole')) {
    stretch(line, pixels / fontSize);
    return;
  }
  const letters = line.children as HTMLCollectionOf<HTMLElement>;
  const fit = fitLine(line.dataset.text ?? '', pixels / fontSize + Number(line.dataset.trim ?? 0), Number(line.dataset.ramp ?? 85));
  line.style.transform = fit.scale < 1 ? `scaleX(${fit.scale.toFixed(4)})` : 'none';
  for (let i = 0; i < letters.length; i += 1) {
    letters[i]!.style.fontStretch = `${fit.widths[i]!.toFixed(1)}%`;
    letters[i]!.style.marginRight = i < letters.length - 1 && fit.tracking > 0 ? `${fit.tracking.toFixed(4)}em` : '';
  }
}

/** Builds the element a <Press> renders, for lines that change after the page has loaded. */
export function makeLine(text: string, ramp: number): HTMLElement {
  const line = document.createElement('span');
  const byLetter = setsByLetter(text);
  line.className = byLetter ? 'press' : 'press whole';
  line.dataset.text = text;
  line.dataset.ramp = String(ramp);
  line.append(...(byLetter ? [...text] : [text]).map((part) => {
    const span = document.createElement('span');
    span.textContent = part;
    return span;
  }));
  return line;
}

const KASHIDA = '\u0640';
const measured = new WeakMap<HTMLElement, { natural: number; stroke: number }>();

/**
 * Lines in scripts the display font lacks. Arabic grows the way it does in print, by lengthening the
 * stroke that joins two letters, wherever the translation marks one. Everything else is scaled.
 */
function stretch(line: HTMLElement, em: number): void {
  const word = line.firstElementChild as HTMLElement;
  const text = line.dataset.text ?? '';
  const long = (strokes: number): string => text.replace(KASHIDA, KASHIDA.repeat(strokes));
  let size = measured.get(line);
  if (!size) {
    const px = parseFloat(getComputedStyle(word).fontSize);
    const width = (strokes: number): number => {
      word.textContent = long(strokes);
      return word.offsetWidth / px;
    };
    const natural = width(1);
    size = { natural, stroke: text.includes(KASHIDA) ? (width(11) - natural) / 10 : 0 };
    measured.set(line, size);
  }
  const strokes = size.stroke > 0 ? Math.max(1, 1 + Math.floor((em - size.natural) / size.stroke)) : 1;
  const shown = long(strokes);
  if (word.textContent !== shown) word.textContent = shown;
  word.style.transform = `scaleX(${(em / (size.natural + (strokes - 1) * size.stroke)).toFixed(4)})`;
}

/** Adds .in the first time an element is on screen, for bars that should be seen growing. */
export function reveal(element: Element, threshold = 0.5): void {
  if (calm()) return;
  element.classList.add('wait');
  const seen = new IntersectionObserver((entries) => {
    if (!entries.some((entry) => entry.isIntersecting)) return;
    seen.disconnect();
    element.classList.remove('wait');
  }, { threshold });
  seen.observe(element);
}

export const calm = (): boolean => matchMedia('(prefers-reduced-motion: reduce)').matches;

/** Damped spring from `from` to `to`, with an optional starting speed in px/s; calls `paint` each frame. Returns a cancel function. */
export function spring(from: number, to: number, paint: (value: number) => void, stiffness = 170, damping = 17, push = 0): () => void {
  if (calm()) {
    paint(to);
    return () => undefined;
  }
  let position = from;
  let velocity = push;
  let previous = performance.now();
  let frame = requestAnimationFrame(function tick(now) {
    const elapsed = Math.min(0.032, (now - previous) / 1000);
    previous = now;
    for (let i = 0; i < 4; i += 1) {
      velocity += (stiffness * (to - position) - damping * velocity) * (elapsed / 4);
      position += velocity * (elapsed / 4);
    }
    if (Math.abs(to - position) < 0.2 && Math.abs(velocity) < 2) {
      paint(to);
      return;
    }
    paint(position);
    frame = requestAnimationFrame(tick);
  });
  return () => cancelAnimationFrame(frame);
}
