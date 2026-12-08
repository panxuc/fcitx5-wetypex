#pragma once

#include <cstdint>

namespace wetype {
inline bool isPunctuationOverrideKey(uint32_t key) {
  return (key >= 0x21 && key <= 0x2f) || (key >= 0x3a && key <= 0x40) ||
         (key >= 0x5b && key <= 0x60) || (key >= 0x7b && key <= 0x7e);
}

inline bool isPunctuationOverrideValue(uint32_t scalar) {
  return scalar >= 0x21 && scalar <= 0x10ffff &&
         !(scalar >= 0x7f && scalar <= 0xa0) && scalar != 0xad &&
         !(scalar >= 0x2000 && scalar <= 0x200f) &&
         !(scalar >= 0x2028 && scalar <= 0x202f) &&
         !(scalar >= 0x205f && scalar <= 0x206f) &&
         !(scalar >= 0xd800 && scalar <= 0xdfff) &&
         scalar != 0x1680 && scalar != 0x180e && scalar != 0x3000 &&
         scalar != 0xfeff;
}
} // namespace wetype
