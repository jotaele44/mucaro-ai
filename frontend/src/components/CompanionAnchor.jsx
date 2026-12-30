import React, { useCallback, useEffect, useLayoutEffect, useRef } from "react";
import { perchOrder, perchVisible } from "../companionPerch.js";

// Longer than the sidebar's 320ms slide: the perches are measured once they have stopped moving.
const SIDEBAR_SETTLE_MS = 360;
const SCROLL_SETTLE_MS = 120;

const viewport = () => ({ left: 0, top: 0, right: window.innerWidth, bottom: window.innerHeight });

function measure(name) {
  const slot = document.querySelector(`[data-companion-perch="${name}"]`);
  if (!slot) return null;
  const rect = slot.getBoundingClientRect();
  const clips = [viewport()];
  const scroller = slot.closest(".workspace, .sidebar");
  if (scroller) clips.push(scroller.getBoundingClientRect());
  return perchVisible(rect, clips) ? rect : null;
}

// The one element the companion controller follows. It lies over the current perch, takes no pointer events and
// stays mounted across views, so a change of page is a new place to fly to and never a new owl.
export function CompanionAnchor({ view, mood, sidebar }) {
  const ref = useRef(null);
  const wanted = useRef(null);
  const holdUntil = useRef(0);
  const lastOpen = useRef(sidebar.open);
  const { mobile, open, instant } = sidebar;
  wanted.current = { view, mobile, sidebarOpen: open };

  const place = useCallback(() => {
    const anchor = ref.current;
    if (!anchor || performance.now() < holdUntil.current) return;
    let found = null;
    const name = perchOrder(wanted.current).find((candidate) => (found = measure(candidate)));
    if (anchor.hidden !== !name) anchor.hidden = !name;
    if (!name) return;
    if (anchor.dataset.perch !== name) anchor.dataset.perch = name;
    for (const side of ["left", "top", "width", "height"]) {
      const value = `${Math.round(found[side] * 10) / 10}px`;
      if (anchor.style[side] !== value) anchor.style[side] = value;
    }
  }, []);

  // On a wide screen the sidebar's slide moves the page too, so the perch is read after it.
  useLayoutEffect(() => {
    if (lastOpen.current === open) return undefined;
    lastOpen.current = open;
    if (!mobile && !instant) holdUntil.current = performance.now() + SIDEBAR_SETTLE_MS - 20;
    const timer = window.setTimeout(() => {
      holdUntil.current = 0;
      place();
      // Same value on purpose: the controller watches this attribute and looks again at what covers the owl.
      const anchor = ref.current;
      if (anchor?.dataset.perch) anchor.dataset.perch = anchor.dataset.perch;
    }, SIDEBAR_SETTLE_MS);
    return () => {
      window.clearTimeout(timer);
      holdUntil.current = 0;
    };
  }, [open, mobile, instant, place]);

  // After every render of the shell: a view change, a banner or a badge can move a perch.
  useLayoutEffect(place);

  useEffect(() => {
    let timer;
    const onScroll = () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(place, SCROLL_SETTLE_MS);
    };
    const observer = new ResizeObserver(place);
    observer.observe(ref.current.parentElement);
    window.addEventListener("resize", place);
    document.addEventListener("scroll", onScroll, true);
    return () => {
      window.clearTimeout(timer);
      observer.disconnect();
      window.removeEventListener("resize", place);
      document.removeEventListener("scroll", onScroll, true);
    };
  }, [place]);

  return <span ref={ref} className="companion-anchor" data-mucaro-baby="" data-mood={mood} aria-hidden="true" />;
}
