#include "virtual-keyboard.h"
#include <linux/input-event-codes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <wayland-client.h>
#include <xkbcommon/xkbcommon.h>

struct globals {
  struct wl_seat *seat;
  struct zwp_virtual_keyboard_manager_v1 *manager;
};

static void global(void *data, struct wl_registry *registry, uint32_t name,
                   const char *interface, uint32_t version) {
  (void)version;
  struct globals *globals = data;
  if (!globals->seat && !strcmp(interface, wl_seat_interface.name))
    globals->seat = wl_registry_bind(registry, name, &wl_seat_interface, 1);
  if (!globals->manager &&
      !strcmp(interface, zwp_virtual_keyboard_manager_v1_interface.name))
    globals->manager = wl_registry_bind(
        registry, name, &zwp_virtual_keyboard_manager_v1_interface, 1);
}

static void removed(void *data, struct wl_registry *registry, uint32_t name) {
  (void)data;
  (void)registry;
  (void)name;
}

static void send_key(struct zwp_virtual_keyboard_v1 *keyboard,
                     struct xkb_state *state, uint32_t key, int pressed) {
  struct timespec now;
  clock_gettime(CLOCK_MONOTONIC, &now);
  const uint32_t time = now.tv_sec * 1000u + now.tv_nsec / 1000000u;
  zwp_virtual_keyboard_v1_key(keyboard, time, key, pressed);
  xkb_state_update_key(state, key + 8, pressed ? XKB_KEY_DOWN : XKB_KEY_UP);
  zwp_virtual_keyboard_v1_modifiers(
      keyboard, xkb_state_serialize_mods(state, XKB_STATE_MODS_DEPRESSED), 0, 0, 0);
}

static int settle(struct wl_display *display) {
  if (wl_display_roundtrip(display) < 0)
    return 0;
  // The new virtual keyboard needs a client turn to publish its keymap.
  const struct timespec pause = {0, 45000000};
  nanosleep(&pause, NULL);
  return 1;
}

int main(int argc, char **argv) {
  uint32_t modifiers[] = {KEY_LEFTCTRL, KEY_LEFTALT, KEY_LEFTSHIFT};
  int count;
  if (argc != 2)
    return 2;
  if (!strcmp(argv[1], "desktop"))
    count = 1;
  else if (!strcmp(argv[1], "terminal")) {
    modifiers[1] = KEY_LEFTSHIFT;
    count = 2;
  } else if (!strcmp(argv[1], "moonlight"))
    count = 3;
  else
    return 2;

  int result = 1;
  struct wl_display *display = wl_display_connect(NULL);
  if (!display)
    return result;
  struct wl_registry *registry = wl_display_get_registry(display);
  static const struct wl_registry_listener listener = {global, removed};
  struct globals globals = {0};
  struct zwp_virtual_keyboard_v1 *keyboard = NULL;
  struct xkb_context *context = NULL;
  struct xkb_keymap *keymap = NULL;
  struct xkb_state *state = NULL;
  char *description = NULL;
  FILE *file = NULL;
  wl_registry_add_listener(registry, &listener, &globals);
  if (wl_display_roundtrip(display) < 0 || !globals.seat || !globals.manager) {
    fputs("Wayland virtual keyboard is unavailable.\n", stderr);
    goto done;
  }
  context = xkb_context_new(XKB_CONTEXT_NO_FLAGS);
  if (!context)
    goto done;
  // Use ordinary evdev codes as well as keysyms. SDL forwards raw scancodes
  // and may reject modifier shortcuts from a one-symbol keymap.
  const struct xkb_rule_names names = {
      .rules = "evdev", .model = "pc105", .layout = "us"};
  keymap = xkb_keymap_new_from_names(context, &names, XKB_KEYMAP_COMPILE_NO_FLAGS);
  if (!keymap)
    goto done;
  state = xkb_state_new(keymap);
  description = xkb_keymap_get_as_string(keymap, XKB_KEYMAP_FORMAT_TEXT_V1);
  file = tmpfile();
  if (!state || !description || !file)
    goto done;
  const size_t size = strlen(description) + 1;
  if (fwrite(description, 1, size, file) != size || fflush(file) != 0)
    goto done;
  keyboard = zwp_virtual_keyboard_manager_v1_create_virtual_keyboard(
      globals.manager, globals.seat);
  zwp_virtual_keyboard_v1_keymap(keyboard, WL_KEYBOARD_KEYMAP_FORMAT_XKB_V1,
                                fileno(file), size);
  for (int i = 0; i < count; ++i)
    send_key(keyboard, state, modifiers[i], 1);
  if (!settle(display))
    goto done;
  send_key(keyboard, state, KEY_V, 1);
  send_key(keyboard, state, KEY_V, 0);
  for (int i = count - 1; i >= 0; --i)
    send_key(keyboard, state, modifiers[i], 0);
  result = settle(display) ? 0 : 1;

done:
  if (keyboard)
    zwp_virtual_keyboard_v1_destroy(keyboard);
  if (file)
    fclose(file);
  free(description);
  xkb_state_unref(state);
  xkb_keymap_unref(keymap);
  xkb_context_unref(context);
  if (globals.manager)
    zwp_virtual_keyboard_manager_v1_destroy(globals.manager);
  if (globals.seat)
    wl_seat_destroy(globals.seat);
  wl_registry_destroy(registry);
  wl_display_flush(display);
  wl_display_disconnect(display);
  return result;
}
