// A short slide when one workspace replaces another, in the direction of the sidebar list. Home, Chat and Mucarito Agent
// are left out: Mucarito flies between those, measuring its perches as it goes, and a page moving underneath would
// give it the wrong place to land. The slide is only a movement, so text keeps its full contrast throughout.
export const SLIDE_PX = 28;
export const SLIDE_MS = 200;

/** 1 when `to` is further down the list than `from`, -1 when further up, 0 when either is not in the list. */
export function slideDirection(order, from, to) {
  const [a, b] = [order.indexOf(from), order.indexOf(to)];
  return a < 0 || b < 0 ? 0 : Math.sign(b - a);
}

/** Slide `element` into place. Does nothing without a direction or when reduced motion is asked for. */
export function slideWorkspace(element, direction, reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
  if (!element?.animate || !direction || reducedMotion) return null;
  return element.animate(
    [{ transform: `translateX(${direction * SLIDE_PX}px)` }, { transform: "none" }],
    { id: "workspace-slide", duration: SLIDE_MS, easing: "cubic-bezier(0.2, 0.7, 0.3, 1)" },
  );
}
