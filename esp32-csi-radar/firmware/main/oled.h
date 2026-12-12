/* Minimal SSD1306 / SH1106 128x64 I2C driver with a 5x7 font. */
#pragma once

#include <stdbool.h>
#include <stdint.h>

#define OLED_W 128
#define OLED_H 64

bool oled_init(int sda, int scl, bool sh1106);
bool oled_present(void);
void oled_clear(void);
void oled_pixel(int x, int y, bool on);
void oled_hline(int x0, int x1, int y, bool dotted);
void oled_vline(int x, int y0, int y1);
void oled_rect(int x, int y, int w, int h, bool fill);
/* scale 1 = 6x8 cell, 2 = 12x16 cell. Returns x after the text. */
int  oled_text(int x, int y, const char *s, int scale);
/* on=false draws the glyphs as cleared pixels (for text on a filled bar). */
int  oled_text_ex(int x, int y, const char *s, int scale, bool on);
void oled_flush(void);
