// The reward card catalog, their layout in the offer, card icons and
// what picking each card actually does.

use std::{gfx::{mix, rgb}, math::{cos, sin}};

use game::App;

use orb_drift::core::{
    WIDTH,
    PARTICLE_COUNT,
    RARITY_COMMON,
    RARITY_EPIC,
    RARITY_LEGENDARY,
    RARITY_RARE,
    World,
    ammo_is_infinite,
    apply_card,
    card_cost_amount,
    card_cost_kind,
    card_is_weapon,
};

pub fn card_title(card: i64) -> &str {
    match card {
        0 => "SMALL MAG +4",
        1 => "BIG BULLETS +2",
        2 => "FAST FEET",
        3 => "SCRAP CANNON",
        4 => "MEDIUM MAG +2",
        5 => "MAX LIFE +1",
        6 => "DAMAGE +2",
        7 => "RAPID ROUNDS",
        8 => "V SHOT",
        9 => "MAGNET COIL",
        10 => "QUICK SONAR",
        11 => "HOMING BULLETS",
        12 => "LONG INVULN",
        13 => "ARC COIL",
        14 => "VOID LANCE",
        _ => "LOOP CANNON",
    }
}

pub fn card_desc(card: i64) -> &str {
    match card {
        0 => "More rounds in the light magazine",
        1 => "Every bullet is larger",
        2 => "Move faster around the arena",
        3 => "Hits hard, 20% slower rounds",
        4 => "More rounds in the medium magazine",
        5 => "Gain a heart slot and one heart",
        6 => "All weapons deal more damage",
        7 => "Faster, fatter rounds",
        8 => "Two rounds leave in a V",
        9 => "Pulls ammo and hearts to you",
        10 => "Sonar recharges 30% sooner",
        11 => "Rounds strongly track nearby enemies",
        12 => "+0.4s of grace after a hit",
        13 => "Primary fire chains lightning",
        14 => "Piercing, homing, heavy rounds",
        _ => "Rounds fly farther and wrap around the arena",
    }
}

pub fn card_rarity_name(rarity: i64) -> &str {
    match rarity {
        RARITY_COMMON => "COMMON",
        RARITY_RARE => "RARE",
        RARITY_EPIC => "EPIC",
        RARITY_LEGENDARY => "LEGENDARY",
        _ => "MYTHIC",
    }
}

pub fn rarity_color(rarity: i64) -> u32 {
    match rarity {
        RARITY_COMMON => rgb(166, 176, 194),
        RARITY_RARE => rgb(96, 176, 255),
        RARITY_EPIC => rgb(196, 126, 255),
        RARITY_LEGENDARY => rgb(255, 190, 76),
        _ => rgb(255, 92, 128),
    }
}

pub fn card_type_name(card: i64) -> &str {
    if card_is_weapon(card) { "WEAPON" } else { "TRAIT" }
}

// The album groups cards by what they change, not by rarity: a player looking
// for a weapon should not have to scan four quality tiers.
pub fn card_category(card: i64) -> i64 {
    ret match card {
        3 | 8 | 11 | 13 | 14 | 15 => 0,
        0 | 1 | 4 | 6 | 7 => 1,
        2 | 5 | 12 => 2,
        _ => 3,
    };
}

pub fn card_cost_text(card: i64) -> &str {
    match card {
        14 => "2 HEART SLOTS",
        8 => "4 MEDIUM AMMO",
        9 => "3 MEDIUM AMMO",
        10 => "2 MEDIUM AMMO",
        12 => "1 HEAVY AMMO",
        _ => "2 HEAVY AMMO",
    }
}

pub fn ammo_total(w: &World, slot: i64) -> i64 {
    if ammo_is_infinite(slot) {
        ret 999
    }
    w.mag[slot] + w.reserve[slot]
}

// Spend from the magazine first, then from the reserve.
pub fn spend_ammo(w: &mut World, slot: i64, amount: i64) {
    var left: i64 = amount;
    if w.mag[slot] >= left {
        w.mag[slot] -= left;
        ret;
    }
    left -= w.mag[slot];
    w.mag[slot] = 0;
    w.reserve[slot] -= left;
}

pub fn card_affordable(w: &World, card: i64) -> bool {
    let kind: i64 = card_cost_kind(card);
    match kind {
        1 => ammo_total(w, 1) >= card_cost_amount(card),
        2 => ammo_total(w, 2) >= card_cost_amount(card),
        3 => w.max_lives > card_cost_amount(card),
        _ => true,
    }
}

// The album strip keeps the latest 12 picks, newest last. When it is full the
// oldest card falls off the front, so the strip always shows the current build.
pub fn record_owned_card(w: &mut World, card: i64) {
    if w.owned_count < 12 {
        w.owned_cards[w.owned_count] = card;
        w.owned_count += 1;
        ret;
    }
    var shift: i64 = 0;
    while shift < 11 {
        w.owned_cards[shift] = w.owned_cards[shift + 1];
        shift += 1;
    }
    w.owned_cards[11] = card;
}

// Apply one card and play its feedback without touching the offer or chest.
// Shared by the level reward pick and the chest's free card.
pub fn grant_card(w: &mut World, card: i64) {
    apply_card(w, card);
    record_owned_card(w, card);
    // A brief flash: three quarters of a second of banner and ring, gone
    // before it can cover the room the player is about to re-enter.
    w.card_fx = 0.75;
    w.card_fx_card = card;
    let spark_tint: u32 = card_accent(card);
    var spark: i64 = 0;
    while spark < 12 {
        let {
            spark_slot: i64 = spark * 5 % PARTICLE_COUNT,
            spark_angle: f64 = 6.283185307179586 * spark as f64 / 12.0
        };
        w.particle_x[spark_slot] = w.player_x;
        w.particle_y[spark_slot] = w.player_y;
        w.particle_vx[spark_slot] = cos(spark_angle) * 190.0;
        w.particle_vy[spark_slot] = sin(spark_angle) * 190.0;
        w.particle_life[spark_slot] = 0.75;
        w.particle_tint[spark_slot] = spark_tint;
        spark += 1;
    }
}

// Returns false when the card is locked behind its price (ammo or a heart).
pub fn choose_card(w: &mut World, choice: i64) -> bool {
    let {
        kind: i64 = card_cost_kind(w.card_choice[choice]),
        amount: i64 = card_cost_amount(w.card_choice[choice])
    };
    let can_pay: bool = match kind {
        1 => ammo_total(w, 1) >= amount,
        2 => ammo_total(w, 2) >= amount,
        // The mythic price is a heart slot, so one container always remains.
        3 => w.max_lives > amount,
        _ => true,
    };
    if !can_pay {
        w.card_notice = 1.8;
        ret false;
    }
    match kind {
        1 => spend_ammo(w, 1, amount),
        2 => spend_ammo(w, 2, amount),
        3 => {
            w.max_lives -= amount;
            w.lives = if w.lives > w.max_lives { w.max_lives } else { w.lives };
        },
        _ => {},
    }
    grant_card(w, w.card_choice[choice]);
    w.card_active = false;
    w.card_offer_ready = false;
    w.card_notice = 0.0;
    w.card_level_up = false;
    true
}

pub const {CARD_WIDTH: i64 = 224, CARD_HEIGHT: i64 = 300, CARD_TOP: i64 = 170, CARD_GAP: i64 = 12};

pub fn card_x_for(row: i64) -> i64 {
    let total: i64 = CARD_WIDTH * 3 + CARD_GAP * 2;
    (WIDTH - total) / 2 + row * (CARD_WIDTH + CARD_GAP)
}

pub fn card_at(mx: i64, my: i64) -> i64 {
    if my < CARD_TOP || my >= CARD_TOP + CARD_HEIGHT {
        ret -1
    }
    var row: i64 = 0;
    while row < 3 {
        let x: i64 = card_x_for(row);
        if mx >= x && mx < x + CARD_WIDTH {
            ret row
        }
        row += 1;
    }
    0 - 1
}

pub fn card_accent(card: i64) -> u32 {
    ret match card {
        0 => rgb(110, 215, 255),
        1 => rgb(255, 210, 90),
        2 => rgb(255, 110, 100),
        3 => rgb(255, 170, 90),
        4 => rgb(120, 230, 255),
        5 => rgb(255, 120, 200),
        6 => rgb(120, 240, 190),
        7 => rgb(255, 110, 140),
        8 => rgb(140, 255, 150),
        9 => rgb(130, 190, 255),
        10 => rgb(190, 150, 255),
        15 => rgb(120, 235, 220),
        _ => rgb(255, 235, 150),
    };
}

// Small illustration per card, drawn with the same primitives as the HUD so a
// card reads at a glance without adding art assets.
pub fn draw_card_icon(app: &mut App, card: i64, cx: i64, cy: i64) {
    let {color: u32 = card_accent(card), shade: u32 = mix(color, rgb(0, 0, 0), 0.4)};
    app.{
        fill_circle(cx, cy, 23, mix(color, rgb(4, 6, 20), 0.8)),
        circle(cx, cy, 23, shade),
    }
    match card {
        0 => {
            // Small magazine: two upright cartridges with bright noses.
            app.{
                fill_circle(cx - 7, cy - 7, 5, color),
                fill_rect(cx - 12, cy - 7, 11, 18, color),
                fill_rect(cx - 12, cy + 7, 11, 5, shade),
                fill_circle(cx + 7, cy - 7, 5, color),
                fill_rect(cx + 2, cy - 7, 11, 18, color),
                fill_rect(cx + 2, cy + 7, 11, 5, shade),
                fill_rect(cx - 10, cy - 6, 2, 8, mix(color, rgb(255, 255, 255), 0.5)),
                fill_rect(cx + 4, cy - 6, 2, 8, mix(color, rgb(255, 255, 255), 0.5)),
            }
        },
        1 => {
            app.{
                fill_circle(cx - 9, cy + 7, 4, shade),
                fill_circle(cx, cy + 1, 6, color),
                fill_circle(cx + 9, cy - 6, 8, color),
                fill_circle(cx + 9, cy - 6, 3, rgb(255, 255, 255)),
            }
        },
        2 => {
            // Fast feet: a boot with speed streaks behind it.
            app.{
                fill_rect(cx - 4, cy - 12, 7, 16, color),
                fill_rect(cx - 4, cy + 4, 14, 6, color),
                fill_circle(cx + 7, cy + 7, 3, color),
                line(cx - 14, cy - 6, cx - 7, cy - 6, shade),
                line(cx - 14, cy, cx - 6, cy, shade),
                line(cx - 14, cy + 6, cx - 8, cy + 6, shade),
            }
        },
        3 => {
            app.{
                fill_rect(cx - 13, cy - 5, 22, 10, color),
                fill_rect(cx + 9, cy - 8, 6, 16, shade),
                fill_circle(cx - 6, cy + 8, 6, shade),
                fill_circle(cx - 6, cy + 8, 2, rgb(255, 255, 255)),
            }
        },
        4 => {
            // Medium magazine: three upright cartridges.
            app.{
                fill_circle(cx - 10, cy - 7, 4, color),
                fill_rect(cx - 14, cy - 7, 9, 18, color),
                fill_rect(cx - 14, cy + 7, 9, 5, shade),
                fill_circle(cx, cy - 8, 4, color),
                fill_rect(cx - 4, cy - 8, 9, 19, color),
                fill_rect(cx - 4, cy + 7, 9, 5, shade),
                fill_circle(cx + 10, cy - 7, 4, color),
                fill_rect(cx + 6, cy - 7, 9, 18, color),
                fill_rect(cx + 6, cy + 7, 9, 5, shade),
            }
        },
        5 => {
            app.{
                fill_circle(cx - 6, cy - 5, 7, color),
                fill_circle(cx + 6, cy - 5, 7, color),
                fill_rect(cx - 13, cy - 5, 26, 8, color),
                fill_rect(cx - 10, cy + 3, 20, 4, color),
                fill_rect(cx - 6, cy + 7, 12, 4, color),
                fill_rect(cx - 2, cy + 11, 4, 3, color),
            }
        },
        6 => {
            app.{
                line(cx, cy - 14, cx, cy + 14, color),
                line(cx - 14, cy, cx + 14, cy, color),
                line(cx - 9, cy - 9, cx + 9, cy + 9, color),
                line(cx - 9, cy + 9, cx + 9, cy - 9, color),
                fill_circle(cx, cy, 4, rgb(255, 255, 255)),
            }
        },
        7 => {
            // Rapid rounds: three quick streaks with bright tips.
            app.{
                fill_rect(cx - 14, cy - 10, 17, 3, shade),
                fill_circle(cx + 3, cy - 8, 3, color),
                fill_rect(cx - 14, cy - 1, 21, 3, color),
                fill_circle(cx + 8, cy, 4, color),
                fill_rect(cx - 14, cy + 8, 17, 3, shade),
                fill_circle(cx + 3, cy + 10, 3, color),
            }
        },
        8 => {
            app.{
                line(cx - 12, cy - 7, cx + 6, cy - 7, color),
                line(cx + 6, cy - 7, cx + 1, cy - 12, color),
                line(cx + 6, cy - 7, cx + 1, cy - 2, color),
                line(cx - 12, cy + 7, cx + 6, cy + 7, color),
                line(cx + 6, cy + 7, cx + 1, cy + 2, color),
                line(cx + 6, cy + 7, cx + 1, cy + 12, color),
            }
        },
        9 => {
            // Magnet: a U-shaped horseshoe with bright metal poles at the ends.
            app.{
                fill_rect(cx - 12, cy - 12, 24, 8, color),
                fill_rect(cx - 12, cy - 12, 8, 22, color),
                fill_rect(cx + 4, cy - 12, 8, 22, color),
                fill_rect(cx - 12, cy + 2, 8, 8, rgb(235, 240, 250)),
                fill_rect(cx + 4, cy + 2, 8, 8, rgb(235, 240, 250)),
                fill_rect(cx - 4, cy - 4, 8, 2, shade),
            }
        },
        10 => {
            app.{
                circle(cx, cy, 14, shade),
                circle(cx, cy, 9, color),
                circle(cx, cy, 4, color),
                fill_circle(cx, cy, 2, rgb(255, 255, 255)),
            }
        },
        11 => {
            // Homing bullets: a round curving in toward its target.
            app.{
                line(cx - 13, cy + 10, cx - 4, cy + 6, color),
                line(cx - 4, cy + 6, cx + 4, cy - 1, color),
                line(cx + 4, cy - 1, cx + 8, cy - 8, shade),
                fill_circle(cx + 8, cy - 8, 4, color),
                fill_circle(cx + 8, cy - 8, 2, rgb(255, 255, 255)),
            }
        },
        12 => {
            app.{
                line(cx - 11, cy - 11, cx + 11, cy - 11, color),
                line(cx - 11, cy - 11, cx - 11, cy + 2, color),
                line(cx + 11, cy - 11, cx + 11, cy + 2, color),
                line(cx - 11, cy + 2, cx, cy + 14, color),
                line(cx + 11, cy + 2, cx, cy + 14, color),
                fill_rect(cx - 2, cy - 7, 4, 12, rgb(255, 255, 255)),
                fill_rect(cx - 6, cy - 3, 12, 4, rgb(255, 255, 255)),
            }
        },
        13 => {
            // Arc Coil: a lightning bolt with two smaller jumps.
            app.{
                line(cx + 4, cy - 15, cx - 5, cy + 1, color),
                line(cx - 5, cy + 1, cx + 2, cy + 1, color),
                line(cx + 2, cy + 1, cx - 4, cy + 15, color),
                line(cx - 11, cy - 8, cx - 7, cy - 2, shade),
                line(cx - 7, cy - 2, cx - 4, cy - 6, shade),
                line(cx + 9, cy + 7, cx + 13, cy + 2, shade),
                line(cx + 13, cy + 2, cx + 9, cy - 1, shade),
            }
        },
        14 => {
            // Singularity Lance: a long diagonal spear with a bright tip.
            app.{
                line(cx - 14, cy + 14, cx + 8, cy - 8, color),
                line(cx + 8, cy - 8, cx + 2, cy - 11, color),
                line(cx + 8, cy - 8, cx + 11, cy - 2, color),
                line(cx - 6, cy + 6, cx - 3, cy + 11, shade),
                line(cx - 9, cy + 3, cx - 3, cy + 9, shade),
                fill_circle(cx + 8, cy - 8, 3, rgb(255, 255, 255)),
            }
        },
        _ => {
            // Loop Cannon: a stretched barrel with a round leaving its muzzle.
            app.{
                fill_rect(cx - 15, cy - 4, 22, 8, color),
                fill_rect(cx + 4, cy - 7, 6, 14, shade),
                fill_circle(cx + 13, cy, 4, color),
                fill_circle(cx + 13, cy, 2, rgb(255, 255, 255)),
                line(cx - 15, cy - 10, cx - 15, cy + 10, shade),
            }
        },
    }
}

// Compact version of the same illustrations, for the album tiles and the
// collected-cards strip under the minimap. Every glyph stays inside a 20 px
// box so it reads at a glance without dwarfing the card frame.
pub fn draw_card_icon_small(app: &mut App, card: i64, cx: i64, cy: i64) {
    let {color: u32 = card_accent(card), shade: u32 = mix(color, rgb(0, 0, 0), 0.45)};
    app.{
        fill_circle(cx, cy, 10, mix(color, rgb(4, 6, 20), 0.72)),
        circle(cx, cy, 10, shade),
    }
    match card {
        0 => {
            app.{
                fill_circle(cx - 4, cy - 4, 3, color),
                fill_rect(cx - 7, cy - 4, 7, 9, color),
                fill_rect(cx - 7, cy + 4, 7, 3, shade),
                fill_circle(cx + 4, cy - 4, 3, color),
                fill_rect(cx + 1, cy - 4, 7, 9, color),
                fill_rect(cx + 1, cy + 4, 7, 3, shade),
            }
        },
        1 => {
            app.{
                fill_circle(cx, cy, 5, color),
                fill_circle(cx - 2, cy - 2, 2, rgb(255, 255, 255)),
            }
        },
        2 => {
            app.{
                fill_rect(cx - 3, cy - 7, 4, 9, color),
                fill_rect(cx - 3, cy + 2, 9, 4, color),
                fill_circle(cx + 5, cy + 4, 2, color),
                line(cx - 9, cy - 4, cx - 5, cy - 4, shade),
                line(cx - 9, cy, cx - 5, cy, shade),
                line(cx - 8, cy + 4, cx - 5, cy + 4, shade),
            }
        },
        3 => {
            app.{
                fill_rect(cx - 8, cy - 3, 12, 6, color),
                fill_rect(cx + 5, cy - 5, 4, 10, shade),
                fill_circle(cx - 4, cy + 5, 3, shade),
            }
        },
        4 => {
            app.{
                fill_circle(cx - 6, cy - 4, 2, color),
                fill_rect(cx - 8, cy - 4, 5, 9, color),
                fill_rect(cx - 8, cy + 4, 5, 3, shade),
                fill_circle(cx, cy - 5, 2, color),
                fill_rect(cx - 2, cy - 5, 5, 10, color),
                fill_rect(cx - 2, cy + 4, 5, 3, shade),
                fill_circle(cx + 6, cy - 4, 2, color),
                fill_rect(cx + 4, cy - 4, 5, 9, color),
                fill_rect(cx + 4, cy + 4, 5, 3, shade),
            }
        },
        5 => {
            app.{
                fill_circle(cx - 3, cy - 2, 4, color),
                fill_circle(cx + 3, cy - 2, 4, color),
                fill_rect(cx - 6, cy - 1, 12, 5, color),
                fill_rect(cx - 3, cy + 4, 6, 4, color),
            }
        },
        6 => {
            app.{
                line(cx, cy - 7, cx, cy + 7, color),
                line(cx - 7, cy, cx + 7, cy, color),
                line(cx - 4, cy - 4, cx + 4, cy + 4, shade),
                line(cx - 4, cy + 4, cx + 4, cy - 4, shade),
            }
        },
        7 => {
            app.{
                fill_rect(cx - 8, cy - 5, 8, 2, shade),
                fill_circle(cx + 2, cy - 4, 1, color),
                fill_rect(cx - 8, cy - 1, 11, 2, color),
                fill_circle(cx + 5, cy, 2, color),
                fill_rect(cx - 8, cy + 4, 8, 2, shade),
                fill_circle(cx + 2, cy + 5, 1, color),
            }
        },
        8 => {
            app.{
                line(cx - 6, cy - 5, cx + 4, cy - 5, color),
                line(cx + 4, cy - 5, cx + 1, cy - 8, color),
                line(cx - 6, cy + 5, cx + 4, cy + 5, color),
                line(cx + 4, cy + 5, cx + 1, cy + 8, color),
            }
        },
        9 => {
            app.{
                fill_rect(cx - 7, cy - 6, 14, 4, color),
                fill_rect(cx - 7, cy - 6, 4, 12, color),
                fill_rect(cx + 3, cy - 6, 4, 12, color),
                fill_rect(cx - 7, cy + 2, 4, 4, rgb(235, 240, 250)),
                fill_rect(cx + 3, cy + 2, 4, 4, rgb(235, 240, 250)),
            }
        },
        10 => {
            app.{
                circle(cx, cy, 7, shade),
                circle(cx, cy, 4, color),
                fill_circle(cx, cy, 1, rgb(255, 255, 255)),
            }
        },
        11 => {
            app.{
                line(cx - 8, cy + 5, cx - 2, cy + 4, color),
                line(cx - 2, cy + 4, cx + 3, cy - 1, color),
                fill_circle(cx + 5, cy - 4, 3, color),
                fill_circle(cx + 5, cy - 4, 1, rgb(255, 255, 255)),
            }
        },
        12 => {
            app.{
                line(cx - 6, cy - 6, cx + 6, cy - 6, color),
                line(cx - 6, cy - 6, cx - 6, cy + 1, color),
                line(cx + 6, cy - 6, cx + 6, cy + 1, color),
                line(cx - 6, cy + 1, cx, cy + 7, color),
                line(cx + 6, cy + 1, cx, cy + 7, color),
                fill_rect(cx - 1, cy - 3, 2, 6, rgb(255, 255, 255)),
            }
        },
        13 => {
            app.{
                line(cx + 3, cy - 8, cx - 3, cy + 1, color),
                line(cx - 3, cy + 1, cx + 1, cy + 1, color),
                line(cx + 1, cy + 1, cx - 3, cy + 8, color),
            }
        },
        14 => {
            app.{
                line(cx - 7, cy + 7, cx + 5, cy - 5, color),
                line(cx + 5, cy - 5, cx + 1, cy - 7, color),
                line(cx + 5, cy - 5, cx + 7, cy - 1, color),
                fill_circle(cx + 5, cy - 5, 2, rgb(255, 255, 255)),
            }
        },
        _ => {
            app.{
                circle(cx, cy, 7, color),
                line(cx + 3, cy - 7, cx + 7, cy - 4, color),
                line(cx + 7, cy - 4, cx + 2, cy - 3, color),
                fill_circle(cx + 7, cy, 2, shade),
            }
        },
    }
}

// A bold circular arrow for the single reroll: a thick two-ring arc with a
// filled triangular head and a clear gap at the top-right, so it reads as
// "refresh" even inside a 40 px button.
