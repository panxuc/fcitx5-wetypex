#include <optional>

#ifdef WETYPE_HAVE_X11
#include <X11/XKBlib.h>
#endif

// Kept in its own translation unit. X11's None and KeySym macros collide
// with the names used by the input method.
std::optional<bool> wetypeQueryCapsLock() {
#ifdef WETYPE_HAVE_X11
  Display *display = XOpenDisplay(nullptr);
  if (!display)
    return std::nullopt;
  XkbStateRec state{};
  const bool ok = XkbGetState(display, XkbUseCoreKbd, &state) == Success;
  const bool locked = ok && (state.locked_mods & LockMask);
  XCloseDisplay(display);
  return ok ? std::optional<bool>(locked) : std::nullopt;
#else
  return std::nullopt;
#endif
}
