import { useCallback, useEffect, useMemo, useRef, useState } from "react";

// The glass sidebar's state: whether it is shown, and how opaque the panel is.
// The wide-screen choice and the opacity are remembered; below the breakpoint the
// panel is a full-screen overlay that always starts closed.
export const SIDEBAR_KEY = "mucaro.sidebar";
export const SIDEBAR_OPACITY = { min: 0.35, max: 1, initial: 0.72 };
const MOBILE_QUERY = "(max-width: 767.98px)";
const SWIPE_CLOSE_PX = 60;

export const clampOpacity = (value) => {
  const number = Number(value);
  if (!Number.isFinite(number)) return SIDEBAR_OPACITY.initial;
  return Math.min(SIDEBAR_OPACITY.max, Math.max(SIDEBAR_OPACITY.min, Math.round(number * 100) / 100));
};

function read() {
  try {
    const parsed = JSON.parse(window.localStorage.getItem(SIDEBAR_KEY) || "null");
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

function useMobile() {
  const [mobile, setMobile] = useState(() => window.matchMedia(MOBILE_QUERY).matches);
  useEffect(() => {
    const list = window.matchMedia(MOBILE_QUERY);
    const update = () => setMobile(list.matches);
    update();
    list.addEventListener("change", update);
    return () => list.removeEventListener("change", update);
  }, []);
  return mobile;
}

export function useSidebar() {
  const mobile = useMobile();
  const [saved] = useState(read);
  const [desktopOpen, setDesktopOpen] = useState(typeof saved.desktopOpen === "boolean" ? saved.desktopOpen : true);
  const [mobileOpen, setMobileOpen] = useState(false);
  // Crossing the breakpoint swaps the layout at once; only a person's toggle animates.
  const [lastMobile, setLastMobile] = useState(mobile);
  const [instant, setInstant] = useState(false);
  if (lastMobile !== mobile) {
    setLastMobile(mobile);
    setInstant(true);
  }
  useEffect(() => {
    if (!instant) return undefined;
    const timer = setTimeout(() => setInstant(false), 450);
    return () => clearTimeout(timer);
  }, [instant]);
  const [opacity, setOpacityState] = useState(() => clampOpacity(saved.opacity ?? SIDEBAR_OPACITY.initial));
  const toggleRef = useRef(null);
  const closeRef = useRef(null);
  const wasOverlay = useRef(false);

  useEffect(() => setMobileOpen(false), [mobile]);
  useEffect(() => {
    try {
      window.localStorage.setItem(SIDEBAR_KEY, JSON.stringify({ desktopOpen, opacity }));
    } catch {
      /* storage unavailable: the preference is just not remembered */
    }
  }, [desktopOpen, opacity]);

  const open = mobile ? mobileOpen : desktopOpen;
  const setOpen = useCallback((next) => (mobile ? setMobileOpen : setDesktopOpen)((value) => (typeof next === "function" ? next(value) : Boolean(next))), [mobile]);
  const toggle = useCallback(() => setOpen((value) => !value), [setOpen]);
  const closeOnMobile = useCallback(() => {
    if (mobile) setMobileOpen(false);
  }, [mobile]);
  const overlay = mobile && open;

  // Ctrl/Cmd+Backslash shows and hides the panel; Escape closes the overlay.
  useEffect(() => {
    const onKey = (event) => {
      if (event.key === "\\" && (event.ctrlKey || event.metaKey) && !event.altKey) {
        event.preventDefault();
        toggle();
      } else if (event.key === "Escape" && overlay && !event.defaultPrevented) {
        setMobileOpen(false);
      }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [toggle, overlay]);

  // Focus goes into the overlay when it opens and back to the toggle when it closes.
  useEffect(() => {
    if (overlay) closeRef.current?.focus();
    else if (wasOverlay.current) toggleRef.current?.focus();
    wasOverlay.current = overlay;
  }, [overlay]);

  const touch = useRef(null);
  const swipe = useMemo(() => ({
    onTouchStart: (event) => {
      const point = event.touches[0];
      // A drag that starts on the opacity slider (or another field) adjusts it; it never dismisses.
      const field = event.target?.closest?.('input, select, textarea, [role="slider"]');
      touch.current = point && !field ? { x: point.clientX, y: point.clientY } : null;
    },
    onTouchEnd: (event) => {
      const start = touch.current;
      const point = event.changedTouches[0];
      touch.current = null;
      if (!start || !point) return;
      const dx = point.clientX - start.x;
      if (dx <= -SWIPE_CLOSE_PX && Math.abs(point.clientY - start.y) < Math.abs(dx)) setMobileOpen(false);
    },
  }), []);

  return {
    mobile, instant, open, overlay, setOpen, toggle, closeOnMobile, swipe, toggleRef, closeRef,
    opacity,
    setOpacity: useCallback((value) => setOpacityState(clampOpacity(value)), []),
    resetOpacity: useCallback(() => setOpacityState(SIDEBAR_OPACITY.initial), []),
  };
}
