// The last two days of readings, one row every 30 seconds, so that Shunt can fetch
// what it missed while the Wi-Fi, the Pi or Shunt itself was down. It is kept in
// memory, so it does not survive the board itself losing power.
//
// The board has no clock. Each row is sent with its age, and Shunt works out the time.
#pragma once

#include <array>
#include <cmath>
#include <cstdint>
#include <initializer_list>

#include "esphome/components/json/json_util.h"
#include "esphome/core/hal.h"

constexpr uint32_t HISTORY_ROWS = 2 * 24 * 60 * 2;
constexpr uint32_t HISTORY_PAGE = 50;
constexpr int16_t HISTORY_NOTHING = INT16_MIN;

// Values are stored in tenths or hundredths, to fit more of them.
template<size_t N, int SCALE> class History {
 public:
  explicit History(std::array<const char *, N> names) : names_(names) {}

  void add(std::array<float, N> values) {
    Row &row = this->rows_[this->count_++ % HISTORY_ROWS];
    row.at = esphome::millis();
    for (size_t i = 0; i < N; i++) {
      float scaled = std::round(values[i] * SCALE);
      row.values[i] = std::abs(scaled) <= INT16_MAX ? (int16_t) scaled : HISTORY_NOTHING;  // also if not a number
    }
  }

  // The rows after number `after` (-1 for all) that are at most `max_age` seconds
  // old, oldest first. The caller asks again from the last one until none are left.
  void page(int32_t after, int32_t max_age, JsonObject root) const {
    JsonArray names = root["names"].to<JsonArray>();
    for (const char *name : this->names_)
      names.add(name);
    JsonArray rows = root["rows"].to<JsonArray>();
    const uint32_t now = esphome::millis();
    uint32_t number = this->count_ > HISTORY_ROWS ? this->count_ - HISTORY_ROWS : 0;
    if (after >= 0 && (uint32_t) after + 1 > number)
      number = after + 1;
    for (; number < this->count_ && rows.size() < HISTORY_PAGE; number++) {
      const Row &row = this->rows_[number % HISTORY_ROWS];
      const uint32_t age = now - row.at;  // right even when millis() has started over
      if (age / 1000 > (uint32_t) max_age)
        continue;
      JsonArray out = rows.add<JsonArray>();
      out.add(number);
      out.add(age);
      for (int16_t value : row.values) {
        if (value == HISTORY_NOTHING) {
          out.add(nullptr);
        } else {
          out.add((float) value / SCALE);
        }
      }
    }
  }

 protected:
  struct Row {
    uint32_t at;
    int16_t values[N];
  };
  std::array<const char *, N> names_;
  std::array<Row, HISTORY_ROWS> rows_{};
  uint32_t count_{0};
};

// One for each board. Only the one its file uses takes up memory.
inline History<4, 100> &box_history() {
  static History<4, 100> history{{"Box temperature", "Fridge temperature", "Outside air temperature", "Fan"}};
  return history;
}

inline History<2, 10> &water_history() {
  static History<2, 10> history{{"Fresh distance", "Grey distance"}};
  return history;
}
