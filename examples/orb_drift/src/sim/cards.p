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
        RARITY_COMMON => 166 |> rgb(176, 194),
        RARITY_RARE => 96 |> rgb(176, 255),
        RARITY_EPIC => 196 |> rgb(126, 255),
        RARITY_LEGENDARY => 255 |> rgb(190, 76),
        _ => 255 |> rgb(92, 128),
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
    if slot |> ammo_is_infinite() {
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
    let kind: i64 = card |> card_cost_kind();
    match kind {
        1 => w |> ammo_total(1) >= card |> card_cost_amount(),
        2 => w |> ammo_total(2) >= card |> card_cost_amount(),
        3 => w.max_lives > card |> card_cost_amount(),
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
    w |> apply_card(card);
    w |> record_owned_card(card);
    // A brief flash: three quarters of a second of banner and ring, gone
    // before it can cover the room the player is about to re-enter.
    w.card_fx = 0.75;
    w.card_fx_card = card;
    let spark_tint: u32 = card |> card_accent();
    var spark: i64 = 0;
    while spark < 12 {
        let {
            spark_slot: i64 = spark * 5 % PARTICLE_COUNT,
            spark_angle: f64 = 6.283185307179586 * spark as f64 / 12.0
        };
        w.particle_x[spark_slot] = w.player_x;
        w.particle_y[spark_slot] = w.player_y;
        w.particle_vx[spark_slot] = (spark_angle |> cos()) * 190.0;
        w.particle_vy[spark_slot] = (spark_angle |> sin()) * 190.0;
        w.particle_life[spark_slot] = 0.75;
        w.particle_tint[spark_slot] = spark_tint;
        spark += 1;
    }
}

// Returns false when the card is locked behind its price (ammo or a heart).
pub fn choose_card(w: &mut World, choice: i64) -> bool {
    let {
        kind: i64 = w.card_choice[choice] |> card_cost_kind(),
        amount: i64 = w.card_choice[choice] |> card_cost_amount()
    };
    let can_pay: bool = match kind {
        1 => w |> ammo_total(1) >= amount,
        2 => w |> ammo_total(2) >= amount,
        // The mythic price is a heart slot, so one container always remains.
        3 => w.max_lives > amount,
        _ => true,
    };
    if !can_pay {
        w.card_notice = 1.8;
        ret false;
    }
    match kind {
        1 => w |> spend_ammo(1, amount),
        2 => w |> spend_ammo(2, amount),
        3 => {
            w.max_lives -= amount;
            w.lives = if w.lives > w.max_lives { w.max_lives } else { w.lives };
        },
        _ => {},
    }
    w |> grant_card(w.card_choice[choice]);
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
        let x: i64 = row |> card_x_for();
        if mx >= x && mx < x + CARD_WIDTH {
            ret row
        }
        row += 1;
    }
    0 - 1
}

pub fn card_accent(card: i64) -> u32 {
    ret match card {
        0 => 110 |> rgb(215, 255),
        1 => 255 |> rgb(210, 90),
        2 => 255 |> rgb(110, 100),
        3 => 255 |> rgb(170, 90),
        4 => 120 |> rgb(230, 255),
        5 => 255 |> rgb(120, 200),
        6 => 120 |> rgb(240, 190),
        7 => 255 |> rgb(110, 140),
        8 => 140 |> rgb(255, 150),
        9 => 130 |> rgb(190, 255),
        10 => 190 |> rgb(150, 255),
        15 => 120 |> rgb(235, 220),
        _ => 255 |> rgb(235, 150),
    };
}

// Small illustration per card, drawn with the same primitives as the HUD so a
// card reads at a glance without adding art assets.
pub fn draw_card_icon(app: &mut App, card: i64, cx: i64, cy: i64) {
    let {color: u32 = card |> card_accent(), shade: u32 = color |> mix(0 |> rgb(0, 0), 0.4)};
    app.{
        cx |> fill_circle(cy, 23, color |> mix(4 |> rgb(6, 20), 0.8)),
        cx |> circle(cy, 23, shade),
    }
    match card {
        0 => {
            // Small magazine: two upright cartridges with bright noses.
            app.{
                cx - 7 |> fill_circle(cy - 7, 5, color),
                cx - 12 |> fill_rect(cy - 7, 11, 18, color),
                cx - 12 |> fill_rect(cy + 7, 11, 5, shade),
                cx + 7 |> fill_circle(cy - 7, 5, color),
                cx + 2 |> fill_rect(cy - 7, 11, 18, color),
                cx + 2 |> fill_rect(cy + 7, 11, 5, shade),
                cx - 10 |> fill_rect(cy - 6, 2, 8, color |> mix(255 |> rgb(255, 255), 0.5)),
                cx + 4 |> fill_rect(cy - 6, 2, 8, color |> mix(255 |> rgb(255, 255), 0.5)),
            }
        },
        1 => {
            app.{
                cx - 9 |> fill_circle(cy + 7, 4, shade),
                cx |> fill_circle(cy + 1, 6, color),
                cx + 9 |> fill_circle(cy - 6, 8, color),
                cx + 9 |> fill_circle(cy - 6, 3, 255 |> rgb(255, 255)),
            }
        },
        2 => {
            // Fast feet: a boot with speed streaks behind it.
            app.{
                cx - 4 |> fill_rect(cy - 12, 7, 16, color),
                cx - 4 |> fill_rect(cy + 4, 14, 6, color),
                cx + 7 |> fill_circle(cy + 7, 3, color),
                cx - 14 |> line(cy - 6, cx - 7, cy - 6, shade),
                cx - 14 |> line(cy, cx - 6, cy, shade),
                cx - 14 |> line(cy + 6, cx - 8, cy + 6, shade),
            }
        },
        3 => {
            app.{
                cx - 13 |> fill_rect(cy - 5, 22, 10, color),
                cx + 9 |> fill_rect(cy - 8, 6, 16, shade),
                cx - 6 |> fill_circle(cy + 8, 6, shade),
                cx - 6 |> fill_circle(cy + 8, 2, 255 |> rgb(255, 255)),
            }
        },
        4 => {
            // Medium magazine: three upright cartridges.
            app.{
                cx - 10 |> fill_circle(cy - 7, 4, color),
                cx - 14 |> fill_rect(cy - 7, 9, 18, color),
                cx - 14 |> fill_rect(cy + 7, 9, 5, shade),
                cx |> fill_circle(cy - 8, 4, color),
                cx - 4 |> fill_rect(cy - 8, 9, 19, color),
                cx - 4 |> fill_rect(cy + 7, 9, 5, shade),
                cx + 10 |> fill_circle(cy - 7, 4, color),
                cx + 6 |> fill_rect(cy - 7, 9, 18, color),
                cx + 6 |> fill_rect(cy + 7, 9, 5, shade),
            }
        },
        5 => {
            app.{
                cx - 6 |> fill_circle(cy - 5, 7, color),
                cx + 6 |> fill_circle(cy - 5, 7, color),
                cx - 13 |> fill_rect(cy - 5, 26, 8, color),
                cx - 10 |> fill_rect(cy + 3, 20, 4, color),
                cx - 6 |> fill_rect(cy + 7, 12, 4, color),
                cx - 2 |> fill_rect(cy + 11, 4, 3, color),
            }
        },
        6 => {
            app.{
                cx |> line(cy - 14, cx, cy + 14, color),
                cx - 14 |> line(cy, cx + 14, cy, color),
                cx - 9 |> line(cy - 9, cx + 9, cy + 9, color),
                cx - 9 |> line(cy + 9, cx + 9, cy - 9, color),
                cx |> fill_circle(cy, 4, 255 |> rgb(255, 255)),
            }
        },
        7 => {
            // Rapid rounds: three quick streaks with bright tips.
            app.{
                cx - 14 |> fill_rect(cy - 10, 17, 3, shade),
                cx + 3 |> fill_circle(cy - 8, 3, color),
                cx - 14 |> fill_rect(cy - 1, 21, 3, color),
                cx + 8 |> fill_circle(cy, 4, color),
                cx - 14 |> fill_rect(cy + 8, 17, 3, shade),
                cx + 3 |> fill_circle(cy + 10, 3, color),
            }
        },
        8 => {
            app.{
                cx - 12 |> line(cy - 7, cx + 6, cy - 7, color),
                cx + 6 |> line(cy - 7, cx + 1, cy - 12, color),
                cx + 6 |> line(cy - 7, cx + 1, cy - 2, color),
                cx - 12 |> line(cy + 7, cx + 6, cy + 7, color),
                cx + 6 |> line(cy + 7, cx + 1, cy + 2, color),
                cx + 6 |> line(cy + 7, cx + 1, cy + 12, color),
            }
        },
        9 => {
            // Magnet: a U-shaped horseshoe with bright metal poles at the ends.
            app.{
                cx - 12 |> fill_rect(cy - 12, 24, 8, color),
                cx - 12 |> fill_rect(cy - 12, 8, 22, color),
                cx + 4 |> fill_rect(cy - 12, 8, 22, color),
                cx - 12 |> fill_rect(cy + 2, 8, 8, 235 |> rgb(240, 250)),
                cx + 4 |> fill_rect(cy + 2, 8, 8, 235 |> rgb(240, 250)),
                cx - 4 |> fill_rect(cy - 4, 8, 2, shade),
            }
        },
        10 => {
            app.{
                cx |> circle(cy, 14, shade),
                cx |> circle(cy, 9, color),
                cx |> circle(cy, 4, color),
                cx |> fill_circle(cy, 2, 255 |> rgb(255, 255)),
            }
        },
        11 => {
            // Homing bullets: a round curving in toward its target.
            app.{
                cx - 13 |> line(cy + 10, cx - 4, cy + 6, color),
                cx - 4 |> line(cy + 6, cx + 4, cy - 1, color),
                cx + 4 |> line(cy - 1, cx + 8, cy - 8, shade),
                cx + 8 |> fill_circle(cy - 8, 4, color),
                cx + 8 |> fill_circle(cy - 8, 2, 255 |> rgb(255, 255)),
            }
        },
        12 => {
            app.{
                cx - 11 |> line(cy - 11, cx + 11, cy - 11, color),
                cx - 11 |> line(cy - 11, cx - 11, cy + 2, color),
                cx + 11 |> line(cy - 11, cx + 11, cy + 2, color),
                cx - 11 |> line(cy + 2, cx, cy + 14, color),
                cx + 11 |> line(cy + 2, cx, cy + 14, color),
                cx - 2 |> fill_rect(cy - 7, 4, 12, 255 |> rgb(255, 255)),
                cx - 6 |> fill_rect(cy - 3, 12, 4, 255 |> rgb(255, 255)),
            }
        },
        13 => {
            // Arc Coil: a lightning bolt with two smaller jumps.
            app.{
                cx + 4 |> line(cy - 15, cx - 5, cy + 1, color),
                cx - 5 |> line(cy + 1, cx + 2, cy + 1, color),
                cx + 2 |> line(cy + 1, cx - 4, cy + 15, color),
                cx - 11 |> line(cy - 8, cx - 7, cy - 2, shade),
                cx - 7 |> line(cy - 2, cx - 4, cy - 6, shade),
                cx + 9 |> line(cy + 7, cx + 13, cy + 2, shade),
                cx + 13 |> line(cy + 2, cx + 9, cy - 1, shade),
            }
        },
        14 => {
            // Singularity Lance: a long diagonal spear with a bright tip.
            app.{
                cx - 14 |> line(cy + 14, cx + 8, cy - 8, color),
                cx + 8 |> line(cy - 8, cx + 2, cy - 11, color),
                cx + 8 |> line(cy - 8, cx + 11, cy - 2, color),
                cx - 6 |> line(cy + 6, cx - 3, cy + 11, shade),
                cx - 9 |> line(cy + 3, cx - 3, cy + 9, shade),
                cx + 8 |> fill_circle(cy - 8, 3, 255 |> rgb(255, 255)),
            }
        },
        _ => {
            // Loop Cannon: a stretched barrel with a round leaving its muzzle.
            app.{
                cx - 15 |> fill_rect(cy - 4, 22, 8, color),
                cx + 4 |> fill_rect(cy - 7, 6, 14, shade),
                cx + 13 |> fill_circle(cy, 4, color),
                cx + 13 |> fill_circle(cy, 2, 255 |> rgb(255, 255)),
                cx - 15 |> line(cy - 10, cx - 15, cy + 10, shade),
            }
        },
    }
}

// Compact version of the same illustrations, for the album tiles and the
// collected-cards strip under the minimap. Every glyph stays inside a 20 px
// box so it reads at a glance without dwarfing the card frame.
pub fn draw_card_icon_small(app: &mut App, card: i64, cx: i64, cy: i64) {
    let {color: u32 = card |> card_accent(), shade: u32 = color |> mix(0 |> rgb(0, 0), 0.45)};
    app.{
        cx |> fill_circle(cy, 10, color |> mix(4 |> rgb(6, 20), 0.72)),
        cx |> circle(cy, 10, shade),
    }
    match card {
        0 => {
            app.{
                cx - 4 |> fill_circle(cy - 4, 3, color),
                cx - 7 |> fill_rect(cy - 4, 7, 9, color),
                cx - 7 |> fill_rect(cy + 4, 7, 3, shade),
                cx + 4 |> fill_circle(cy - 4, 3, color),
                cx + 1 |> fill_rect(cy - 4, 7, 9, color),
                cx + 1 |> fill_rect(cy + 4, 7, 3, shade),
            }
        },
        1 => {
            app.{
                cx |> fill_circle(cy, 5, color),
                cx - 2 |> fill_circle(cy - 2, 2, 255 |> rgb(255, 255)),
            }
        },
        2 => {
            app.{
                cx - 3 |> fill_rect(cy - 7, 4, 9, color),
                cx - 3 |> fill_rect(cy + 2, 9, 4, color),
                cx + 5 |> fill_circle(cy + 4, 2, color),
                cx - 9 |> line(cy - 4, cx - 5, cy - 4, shade),
                cx - 9 |> line(cy, cx - 5, cy, shade),
                cx - 8 |> line(cy + 4, cx - 5, cy + 4, shade),
            }
        },
        3 => {
            app.{
                cx - 8 |> fill_rect(cy - 3, 12, 6, color),
                cx + 5 |> fill_rect(cy - 5, 4, 10, shade),
                cx - 4 |> fill_circle(cy + 5, 3, shade),
            }
        },
        4 => {
            app.{
                cx - 6 |> fill_circle(cy - 4, 2, color),
                cx - 8 |> fill_rect(cy - 4, 5, 9, color),
                cx - 8 |> fill_rect(cy + 4, 5, 3, shade),
                cx |> fill_circle(cy - 5, 2, color),
                cx - 2 |> fill_rect(cy - 5, 5, 10, color),
                cx - 2 |> fill_rect(cy + 4, 5, 3, shade),
                cx + 6 |> fill_circle(cy - 4, 2, color),
                cx + 4 |> fill_rect(cy - 4, 5, 9, color),
                cx + 4 |> fill_rect(cy + 4, 5, 3, shade),
            }
        },
        5 => {
            app.{
                cx - 3 |> fill_circle(cy - 2, 4, color),
                cx + 3 |> fill_circle(cy - 2, 4, color),
                cx - 6 |> fill_rect(cy - 1, 12, 5, color),
                cx - 3 |> fill_rect(cy + 4, 6, 4, color),
            }
        },
        6 => {
            app.{
                cx |> line(cy - 7, cx, cy + 7, color),
                cx - 7 |> line(cy, cx + 7, cy, color),
                cx - 4 |> line(cy - 4, cx + 4, cy + 4, shade),
                cx - 4 |> line(cy + 4, cx + 4, cy - 4, shade),
            }
        },
        7 => {
            app.{
                cx - 8 |> fill_rect(cy - 5, 8, 2, shade),
                cx + 2 |> fill_circle(cy - 4, 1, color),
                cx - 8 |> fill_rect(cy - 1, 11, 2, color),
                cx + 5 |> fill_circle(cy, 2, color),
                cx - 8 |> fill_rect(cy + 4, 8, 2, shade),
                cx + 2 |> fill_circle(cy + 5, 1, color),
            }
        },
        8 => {
            app.{
                cx - 6 |> line(cy - 5, cx + 4, cy - 5, color),
                cx + 4 |> line(cy - 5, cx + 1, cy - 8, color),
                cx - 6 |> line(cy + 5, cx + 4, cy + 5, color),
                cx + 4 |> line(cy + 5, cx + 1, cy + 8, color),
            }
        },
        9 => {
            app.{
                cx - 7 |> fill_rect(cy - 6, 14, 4, color),
                cx - 7 |> fill_rect(cy - 6, 4, 12, color),
                cx + 3 |> fill_rect(cy - 6, 4, 12, color),
                cx - 7 |> fill_rect(cy + 2, 4, 4, 235 |> rgb(240, 250)),
                cx + 3 |> fill_rect(cy + 2, 4, 4, 235 |> rgb(240, 250)),
            }
        },
        10 => {
            app.{
                cx |> circle(cy, 7, shade),
                cx |> circle(cy, 4, color),
                cx |> fill_circle(cy, 1, 255 |> rgb(255, 255)),
            }
        },
        11 => {
            app.{
                cx - 8 |> line(cy + 5, cx - 2, cy + 4, color),
                cx - 2 |> line(cy + 4, cx + 3, cy - 1, color),
                cx + 5 |> fill_circle(cy - 4, 3, color),
                cx + 5 |> fill_circle(cy - 4, 1, 255 |> rgb(255, 255)),
            }
        },
        12 => {
            app.{
                cx - 6 |> line(cy - 6, cx + 6, cy - 6, color),
                cx - 6 |> line(cy - 6, cx - 6, cy + 1, color),
                cx + 6 |> line(cy - 6, cx + 6, cy + 1, color),
                cx - 6 |> line(cy + 1, cx, cy + 7, color),
                cx + 6 |> line(cy + 1, cx, cy + 7, color),
                cx - 1 |> fill_rect(cy - 3, 2, 6, 255 |> rgb(255, 255)),
            }
        },
        13 => {
            app.{
                cx + 3 |> line(cy - 8, cx - 3, cy + 1, color),
                cx - 3 |> line(cy + 1, cx + 1, cy + 1, color),
                cx + 1 |> line(cy + 1, cx - 3, cy + 8, color),
            }
        },
        14 => {
            app.{
                cx - 7 |> line(cy + 7, cx + 5, cy - 5, color),
                cx + 5 |> line(cy - 5, cx + 1, cy - 7, color),
                cx + 5 |> line(cy - 5, cx + 7, cy - 1, color),
                cx + 5 |> fill_circle(cy - 5, 2, 255 |> rgb(255, 255)),
            }
        },
        _ => {
            app.{
                cx |> circle(cy, 7, color),
                cx + 3 |> line(cy - 7, cx + 7, cy - 4, color),
                cx + 7 |> line(cy - 4, cx + 2, cy - 3, color),
                cx + 7 |> fill_circle(cy, 2, shade),
            }
        },
    }
}

// A bold circular arrow for the single reroll: a thick two-ring arc with a
// filled triangular head and a clear gap at the top-right, so it reads as
// "refresh" even inside a 40 px button.
