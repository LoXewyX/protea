// World rendering for the play scene: entities, minimap, doors and chest.

use std::{gfx::{mix, rgb}, math::{clamp_f64, sin, sqrt}};

use game::{App, capture_frame, slide_frame};

use orb_drift::{
    core::{
        ammo_is_infinite,
        BULLET_COUNT,
        EBULLET_COLOR,
        ENEMY_COLOR,
        ENEMY_COUNT,
        ENEMY_DARK,
        enemy_radius_for,
        gun_stats,
        HEIGHT,
        invulnerable_time,
        KIND_BEAM,
        KIND_CHARGER,
        KIND_CROSS,
        KIND_MAGE,
        KIND_PACK,
        KIND_SNIPER,
        KIND_SPAWNER,
        KIND_SPLITTER,
        KIND_SUICIDE,
        KIND_WISP,
        LASER_COUNT,
        MAP_SIZE,
        METEOR_COUNT,
        near_shop,
        ORB_COUNT,
        orb_stats,
        OrbStats,
        RELOAD_TIME,
        RESET_HOLD_TIME,
        ROOM_ARTILLERY,
        room_at,
        ROOM_TRANSITION_TIME,
        ROOM_BOSS,
        ROOM_WALL,
        DOOR_SPAN,
        room_has_door,
        ROOM_SHOP,
        ROOM_START,
        SHOP_WARES,
        shop_table_rect,
        shop_wall,
        SONAR_RADIUS,
        SPLITTER_COLOR,
        SUICIDE_COLOR,
        WALL_HEALTH,
        WALL_RADIUS,
        WeaponStats,
        WIDTH,
        World,
    },
    framework::ui::{
        draw_heart,
        draw_stars,
    },
    sim::cards::{
        card_accent,
        card_title,
        draw_card_icon_small,
    },
    sim::round::room_loot_bits,
    sim::session::current_room_type,
    ui::hud::{
        draw_hud_slots,
        draw_hud_top,
    },
    ui::screens::{
        draw_card_choices,
        draw_pause_menu,
        draw_shop,
    },
};

pub fn draw_shields(
    app: &mut App,
    shield_x: &f64[],
    shield_y: &f64[],
    shield_health: &i64[],
    shield_life: &f64[]) {
    var index: i64 = 0;
    while index < len(*shield_x) {
        let shield_time: f64 = (*shield_life)[index];
        if shield_time > 0.0 {
            let {px: i64 = (*shield_x)[index] as i64, py: i64 = (*shield_y)[index] as i64};
            app.{
                fill_circle(px, py, WALL_RADIUS, rgb(74, 40, 110)),
                circle(px, py, WALL_RADIUS, rgb(196, 140, 255)),
                fill_rect(px - 10, py - WALL_RADIUS - 7, 20, 3, rgb(30, 20, 44)),
            }
            // Compute the width right before use: keeping it live across the
            // background fill_rect call corrupts it in the current codegen.
            let bar: i64 = 20 * (*shield_health)[index] / WALL_HEALTH;
            app.fill_rect(px - 10, py - WALL_RADIUS - 7, bar, 3, rgb(205, 160, 255));
            if app.hovered(px - WALL_RADIUS, py - WALL_RADIUS, WALL_RADIUS * 2, WALL_RADIUS * 2) {
                app.text_size(1);
                app.number(px - 8,
                    py + WALL_RADIUS + 4,
                    (*shield_health)[index],
                    rgb(220, 190, 255),
                    1);
            }
        }
        index += 1;
    }
}

pub fn draw_particles(
    app: &mut App,
    particle_x: &f64[],
    particle_y: &f64[],
    particle_life: &f64[],
    particle_tint: &u32[]) {
    var index: i64 = 0;
    while index < len(*particle_x) {
        let life: f64 = (*particle_life)[index];
        if life > 0.0 {
            let {
                fade: f64 = clamp_f64(life * 2.0, 0.0, 1.0),
                color: u32 = mix(rgb(3, 4, 14), (*particle_tint)[index], fade)
            };
            app.fill_rect((*particle_x)[index] as i64, (*particle_y)[index] as i64, 3, 3, color);
        }
        index += 1;
    }
}

pub fn draw_player(app: &mut App, w: &World) {
    let {px: i64 = w.player_x as i64, py: i64 = w.player_y as i64};
    // Invulnerability blinks the body and shows its remaining time above it.
    let blinking: bool = w.invulnerable > 0.0 && ((app.time * 14.0) as i64 % 2 == 0);
    if !blinking {
        var trail: i64 = 1;
        while trail <= 4 {
            let {
                back_x: i64 = (w.player_x - w.velocity_x * 0.012 * trail as f64) as i64,
                back_y: i64 = (w.player_y - w.velocity_y * 0.012 * trail as f64) as i64,
                shade: u32 = mix(rgb(6, 9, 26), rgb(60, 200, 210), 0.32 / trail as f64)
            };
            app.fill_circle(back_x, back_y, 13 - trail, shade);
            trail += 1;
        }
        app.fill_circle(px, py, 16, rgb(20, 80, 50));
        let body: u32 = if w.invulnerable > 0.0 { rgb(255, 240, 180) } else { rgb(90, 245, 170) };
        app.{
            fill_circle(px, py, 12, body),
            fill_circle(px, py, 5, rgb(255, 255, 255)),
            circle(px, py, 18, rgb(200, 255, 220)),
        }
        // Two hands and a gun that changes shape with the selected weapon.
        let {
            aim_raw: f64 = sqrt(w.aim_dx * w.aim_dx + w.aim_dy * w.aim_dy),
            aim_x: f64 = if aim_raw > 0.001 { w.aim_dx / aim_raw } else { 1.0 },
            aim_y: f64 = if aim_raw > 0.001 { w.aim_dy / aim_raw } else { 0.0 },
            side_x: f64 = -aim_y,
            side_y: f64 = aim_x,
            left_hand_x: i64 = (w.player_x - side_x * 13.0 + aim_x * 4.0) as i64,
            left_hand_y: i64 = (w.player_y - side_y * 13.0 + aim_y * 4.0) as i64,
            gun_hand_x: i64 = (w.player_x + side_x * 13.0 + aim_x * 5.0) as i64,
            gun_hand_y: i64 = (w.player_y + side_y * 13.0 + aim_y * 5.0) as i64,
            gun: WeaponStats = gun_stats(w, w.weapon),
            barrel_len: f64 = if w.weapon == 2 { 23.0 } else if w.weapon == 1 { 28.0 } else { 19.0 },
            barrel_half: i64 = if w.weapon == 2 { 2 } else if w.weapon == 1 { 1 } else { 0 },
            tip_x: i64 = (gun_hand_x as f64 + aim_x * barrel_len) as i64,
            tip_y: i64 = (gun_hand_y as f64 + aim_y * barrel_len) as i64
        };
        if w.weapon > 0 {
            let {
                stock_back: f64 = if w.weapon == 2 { 8.0 } else { 5.0 },
                stock_x: i64 = (gun_hand_x as f64 - aim_x * stock_back) as i64,
                stock_y: i64 = (gun_hand_y as f64 - aim_y * stock_back) as i64,
                stock_r: i64 = if w.weapon == 2 { 5 } else { 3 }
            };
            app.fill_circle(stock_x, stock_y, stock_r, mix(gun.color, rgb(20, 16, 30), 0.55));
        }
        var side: i64 = -barrel_half;
        while side <= barrel_half {
            let {
                off_x: i64 = (side_x * side as f64) as i64,
                off_y: i64 = (side_y * side as f64) as i64,
                line_color: u32 = if side == 0 { gun.color } else { mix(gun.color, rgb(20, 16, 30), 0.35) }
            };
            app.line(gun_hand_x + off_x,
                gun_hand_y + off_y,
                tip_x + off_x,
                tip_y + off_y,
                line_color);
            side += 1;
        }
        if w.weapon == 2 {
            app.{
                fill_circle(tip_x, tip_y, 4, gun.color),
                fill_circle(tip_x, tip_y, 2, rgb(255, 240, 220)),
            }
        } else if w.weapon == 1 {
            app.fill_circle(tip_x, tip_y, 2, gun.color);
        } else {
            app.fill_circle(tip_x, tip_y, 1, rgb(230, 248, 255));
        }
        app.{
            fill_circle(left_hand_x, left_hand_y, 6, rgb(20, 80, 50)),
            fill_circle(left_hand_x, left_hand_y, 4, rgb(190, 245, 210)),
            fill_circle(gun_hand_x, gun_hand_y, 6, rgb(20, 80, 50)),
            fill_circle(gun_hand_x, gun_hand_y, 4, rgb(210, 250, 225)),
        }
    }
    if w.invulnerable > 0.0 {
        let ratio: f64 = clamp_f64(w.invulnerable / invulnerable_time(w), 0.0, 1.0);
        app.{
            fill_rect(px - 16, py - 25, 32, 3, rgb(24, 44, 38)),
            fill_rect(px - 16, py - 25, (32.0 * ratio) as i64, 3, rgb(255, 245, 170)),
        }
    }
}

pub fn draw_enemy_bullets(app: &mut App, xs: &f64[], ys: &f64[], life: &f64[]) {
    var index: i64 = 0;
    while index < len(*xs) {
        let remaining: f64 = (*life)[index];
        if remaining > 0.0 {
            app.{
                fill_circle((*xs)[index] as i64, (*ys)[index] as i64, 5, EBULLET_COLOR),
                fill_circle((*xs)[index] as i64, (*ys)[index] as i64, 2, rgb(255, 240, 250)),
            }
        }
        index += 1;
    }
}

pub fn draw_minimap(app: &mut App, w: &World) {
    let {origin_x: i64 = WIDTH - 116, origin_y: i64 = 40, cell: i64 = 10, gap: i64 = 3};
    app.{
        text_size(1),
        text(origin_x, origin_y - 14, "MAP", rgb(140, 160, 200)),
    }
    var my: i64 = 0;
    while my < MAP_SIZE {
        var mx: i64 = 0;
        while mx < MAP_SIZE {
            let index: i64 = my * MAP_SIZE + mx;
            if w.map_seen[index] && w.map_room[index] != 0 {
                let room_type: i64 = w.map_room[index];
                let base_color: u32 = match room_type {
                    ROOM_START => rgb(80, 210, 190),
                    ROOM_ARTILLERY => rgb(230, 170, 70),
                    ROOM_SHOP => rgb(90, 210, 150),
                    ROOM_BOSS => rgb(230, 70, 90),
                    _ => rgb(70, 82, 110),
                };
                let {
                    color: u32 = if w.map_cleared[index] && room_type != ROOM_BOSS { mix(base_color, rgb(20, 50, 40), 0.55) } else { base_color },
                    px: i64 = origin_x + mx * (cell + gap),
                    py: i64 = origin_y + my * (cell + gap)
                };
                app.fill_rect(px, py, cell, cell, color);
                match room_type {
                    ROOM_ARTILLERY => app.fill_rect(px + 3, py + 3, 4, 4, rgb(255, 230, 150)),
                    ROOM_SHOP => app.fill_rect(px + 3, py + 3, 4, 4, rgb(200, 255, 210)),
                    ROOM_BOSS => app.fill_rect(px + 2, py + 2, 6, 6, rgb(255, 210, 220)),
                    _ => {},
                }
                // Tiny corner marks: pink heart, yellow medium ammo, red heavy.
                let {
                    loot: i64 = room_loot_bits(w, mx, my),
                    has_heart: bool = loot & 1 != 0,
                    has_medium: bool = loot & 2 != 0,
                    has_heavy: bool = loot & 4 != 0
                };
                if has_heart {
                    app.fill_rect(px, py, 3, 3, rgb(255, 128, 168));
                }
                if has_medium {
                    app.fill_rect(px, py + 7, 3, 3, rgb(255, 214, 96));
                }
                if has_heavy {
                    app.fill_rect(px + 7, py + 7, 3, 3, rgb(255, 92, 92));
                }
                if mx == w.room_x && my == w.room_y {
                    app.rect(px - 2, py - 2, cell + 4, cell + 4, rgb(255, 255, 255));
                }
            }
            mx += 1;
        }
        my += 1;
    }
}

// Cards collected this run, newest first, in a borderless 6 x 2 grid under
// the minimap. The icons themselves carry the rarity colour; no boxes means
// every card stays inside the arena frame.
pub fn draw_owned_cards(app: &mut App, w: &World) {
    if w.owned_count <= 0 {
        ret
    }
    let {origin_x: i64 = WIDTH - 160, origin_y: i64 = 112, cell: i64 = 22, gap: i64 = 1};
    app.{
        text_size(1),
        text(origin_x, 98, "CARDS", rgb(140, 160, 200)),
    }
    var slot: i64 = 0;
    while slot < w.owned_count && slot < 12 {
        let {
            newest: i64 = w.owned_count - 1 - slot,
            card: i64 = w.owned_cards[newest],
            column: i64 = slot % 6,
            row: i64 = slot / 6,
            x: i64 = origin_x + column * (cell + gap),
            y: i64 = origin_y + row * (cell + gap)
        };
        draw_card_icon_small(app, card, x + cell / 2, y + cell / 2);
        slot += 1;
    }
}

// Post-pick feedback: a short banner with the acquired card and a ring that
// expands from the player, matching the queued card chime.
pub fn draw_card_fx(app: &mut App, w: &World) {
    if w.card_fx <= 0.0 {
        ret
    }
    let {
        accent: u32 = card_accent(w.card_fx_card),
        banner_y: i64 = 128,
        banner_x: i64 = (WIDTH - 276) / 2
    };
    app.{
        fill_rect(banner_x, banner_y, 276, 58, rgb(10, 14, 28)),
        rect(banner_x, banner_y, 276, 58, accent),
        fill_rect(banner_x, banner_y, 276, 2, accent),
    }
    draw_card_icon_small(app, w.card_fx_card, banner_x + 30, banner_y + 29);
    app.{
        text_size(2),
        text(banner_x + 54, banner_y + 12, "CARD ACQUIRED", rgb(255, 240, 200)),
        text_size(1),
        text(banner_x + 54, banner_y + 35, card_title(w.card_fx_card), rgb(220, 235, 250)),
    }
    var progress: f64 = 1.0 - w.card_fx / 0.75;
    progress = if progress < 0.0 { 0.0 } else { progress };
    progress = if progress > 1.0 { 1.0 } else { progress };
    // A short, fast ring: it opens and fades within the banner's 0.75 s
    // instead of sweeping across half the room for nearly two seconds.
    let ring: i64 = (20.0 + progress * 38.0) as i64;
    app.{
        circle(w.player_x as i64, w.player_y as i64, ring, accent),
        circle(w.player_x as i64, w.player_y as i64, ring + 2, mix(accent, rgb(0, 0, 0), 0.5)),
    }
}

// The reticle follows the mouse while mouse aim is active; with arrow keys it
// stays on the last keyboard aim direction instead of snapping to the cursor.
pub fn draw_aim(app: &mut App, w: &World) {
    var {aim_wx: f64 = app.input.mouse_x as f64, aim_wy: f64 = app.input.mouse_y as f64};
    if !w.mouse_aim {
        let {
            key_raw: f64 = sqrt(w.aim_dx * w.aim_dx + w.aim_dy * w.aim_dy),
            key_x: f64 = if key_raw > 0.001 { w.aim_dx / key_raw } else { 1.0 },
            key_y: f64 = if key_raw > 0.001 { w.aim_dy / key_raw } else { 0.0 }
        };
        aim_wx = clamp_f64(w.player_x + key_x * 72.0, 8.0, (WIDTH - 8) as f64);
        aim_wy = clamp_f64(w.player_y + key_y * 72.0, 8.0, (HEIGHT - 8) as f64);
    }
    let {
        aim_px: i64 = aim_wx as i64,
        aim_py: i64 = aim_wy as i64,
        aim_x: f64 = aim_wx - w.player_x,
        aim_y: f64 = aim_wy - w.player_y,
        aim_length: f64 = sqrt(aim_x * aim_x + aim_y * aim_y)
    };
    if aim_length < 10.0 {
        ret
    }
    let {dir_x: f64 = aim_x / aim_length, dir_y: f64 = aim_y / aim_length};
    app.line((w.player_x + dir_x * 20.0) as i64,
        (w.player_y + dir_y * 20.0) as i64,
        (aim_px as f64 - dir_x * 9.0) as i64,
        (aim_py as f64 - dir_y * 9.0) as i64,
        rgb(70, 110, 150));
    app.{
        circle(aim_px, aim_py, 7, rgb(140, 230, 250)),
        line(aim_px - 11, aim_py, aim_px - 4, aim_py, rgb(200, 250, 255)),
        line(aim_px + 4, aim_py, aim_px + 11, aim_py, rgb(200, 250, 255)),
        line(aim_px, aim_py - 11, aim_px, aim_py - 4, rgb(200, 250, 255)),
        line(aim_px, aim_py + 4, aim_px, aim_py + 11, rgb(200, 250, 255)),
    }
    app.fill_rect((w.player_x + dir_x * 18.0) as i64 - 1,
        (w.player_y + dir_y * 18.0) as i64 - 1,
        3,
        3,
        rgb(180, 255, 230));
}

// Layer the arena border in bands: the outer edge is nearly black and the
// inner lip catches a cool highlight, which reads as depth without a shader.
pub fn draw_room_walls(app: &mut App) {
    // Smooth three-tone bevel instead of many hard bands: a near-black outer
    // edge, a lit wall face and a bright inner lip. The frame is drawn first
    // so the floor shadow reads as sitting under it.
    app.{
        fill_rect(0, 0, WIDTH, ROOM_WALL, rgb(24, 30, 48)),
        fill_rect(0, HEIGHT - ROOM_WALL, WIDTH, ROOM_WALL, rgb(18, 24, 38)),
        fill_rect(0, 0, ROOM_WALL, HEIGHT, rgb(22, 28, 44)),
        fill_rect(WIDTH - ROOM_WALL, 0, ROOM_WALL, HEIGHT, rgb(16, 22, 36)),
    }
    var band: i64 = 0;
    let band_count: i64 = (ROOM_WALL - 6) / 4;
    while band < band_count {
        let {
            t: f64 = (band + 1) as f64 / (band_count as f64),
            top_color: u32 = mix(rgb(36, 46, 70), rgb(96, 124, 174), t)
        };
        let offset: i64 = 2 + band * 4;
        app.fill_rect(offset, offset, WIDTH - offset * 2, 4, top_color);
        app.fill_rect(offset,
            HEIGHT - 6 - band * 4,
            WIDTH - offset * 2,
            4,
            mix(top_color, rgb(8, 10, 20), 0.18));
        app.fill_rect(offset, offset, 4, HEIGHT - offset * 2, mix(top_color, rgb(8, 10, 20), 0.10));
        app.fill_rect(WIDTH - 6 - band * 4,
            offset,
            4,
            HEIGHT - offset * 2,
            mix(top_color, rgb(8, 10, 20), 0.28));
        band += 1;
    }
    // Inner lip and the shadow it throws on the floor.
    app.fill_rect(ROOM_WALL - 2, ROOM_WALL - 2, WIDTH - (ROOM_WALL - 2) * 2, 2, rgb(118, 154, 210));
    app.fill_rect(ROOM_WALL - 2,
        HEIGHT - ROOM_WALL,
        WIDTH - (ROOM_WALL - 2) * 2,
        2,
        rgb(82, 108, 154));
    app.fill_rect(ROOM_WALL - 2,
        ROOM_WALL - 2,
        2,
        HEIGHT - (ROOM_WALL - 2) * 2,
        rgb(104, 136, 190));
    app.fill_rect(WIDTH - ROOM_WALL,
        ROOM_WALL - 2,
        2,
        HEIGHT - (ROOM_WALL - 2) * 2,
        rgb(72, 96, 140));
    app.{
        fill_rect(ROOM_WALL, ROOM_WALL, WIDTH - ROOM_WALL * 2, 4, rgb(7, 9, 20)),
        fill_rect(ROOM_WALL, ROOM_WALL, 4, HEIGHT - ROOM_WALL * 2, rgb(8, 11, 24)),
    }
    // Corner posts with a small lit cap.
    app.{
        fill_rect(0, 0, ROOM_WALL + 4, ROOM_WALL + 4, rgb(30, 38, 60)),
        fill_rect(WIDTH - ROOM_WALL - 4, 0, ROOM_WALL + 4, ROOM_WALL + 4, rgb(26, 34, 54)),
        fill_rect(0, HEIGHT - ROOM_WALL - 4, ROOM_WALL + 4, ROOM_WALL + 4, rgb(24, 30, 48)),
    }
    app.fill_rect(WIDTH - ROOM_WALL - 4,
        HEIGHT - ROOM_WALL - 4,
        ROOM_WALL + 4,
        ROOM_WALL + 4,
        rgb(20, 26, 42));
    app.{
        rect(3, 3, ROOM_WALL + 2, ROOM_WALL + 2, rgb(86, 108, 148)),
        rect(WIDTH - ROOM_WALL - 5, 3, ROOM_WALL + 2, ROOM_WALL + 2, rgb(78, 100, 138)),
        rect(3, HEIGHT - ROOM_WALL - 5, ROOM_WALL + 2, ROOM_WALL + 2, rgb(70, 90, 126)),
    }
    app.rect(WIDTH - ROOM_WALL - 5,
        HEIGHT - ROOM_WALL - 5,
        ROOM_WALL + 2,
        ROOM_WALL + 2,
        rgb(62, 82, 116));
    // A few rivets keep the scale readable without tiling the whole border.
    var rivet: i64 = 96;
    while rivet < WIDTH - 20 {
        app.{
            fill_rect(rivet, 6, 2, 2, rgb(126, 156, 200)),
            fill_rect(rivet, HEIGHT - 8, 2, 2, rgb(92, 118, 158)),
        }
        rivet += 96;
    }
    rivet = 96;
    while rivet < HEIGHT - 20 {
        app.{
            fill_rect(6, rivet, 2, 2, rgb(116, 146, 190)),
            fill_rect(WIDTH - 8, rivet, 2, 2, rgb(88, 112, 150)),
        }
        rivet += 96;
    }
}

// Door state bit 0 is open/closed, bit 1 marks the chest room and bit 2 the
// boss approach. Ordinary doors answer to combat: they seal while enemies live
// and open as soon as the room is cleared.
fn door_state(w: &World, dx: i64, dy: i64) -> i64 {
    let {
        open: bool = !w.wave_active && w.wave_prep <= 0.0,
        neighbor: i64 = room_at(w, w.room_x + dx, w.room_y + dy)
    };
    let open_bit: i64 = if open { 1 } else { 0 };
    let kind_bit: i64 = match neighbor {
        ROOM_ARTILLERY => 2,
        ROOM_BOSS => 4,
        _ => 0,
    };
    let progress: i64 = if open { (clamp_f64(w.door_open, 0.0, 1.0) * 255.0) as i64 } else { 0 };
    open_bit | kind_bit | progress << 8
}

fn draw_door(app: &mut App, x: i64, y: i64, width: i64, height: i64, state: i64) {
    let {
        open: bool = state & 1 != 0,
        gold: bool = state & 2 != 0,
        boss: bool = state & 4 != 0,
        progress: i64 = state >> 8 & 255,
        frame: u32 = if gold { rgb(66, 48, 14) } else if boss { rgb(24, 10, 16) } else { rgb(26, 34, 58) },
        face: u32 = if gold { rgb(118, 84, 26) } else if boss { rgb(10, 8, 14) } else { rgb(40, 54, 88) },
        trim: u32 = if gold { rgb(255, 206, 96) } else if boss { rgb(198, 44, 66) } else { rgb(88, 122, 172) }
    };
    app.{
        fill_rect(x, y, width, height, frame),
        fill_rect(x + 2, y + 2, width - 4, height - 4, face),
    }
    let {
        horizontal: bool = width > height,
        inner_x: i64 = x + 3,
        inner_y: i64 = y + 3,
        inner_w: i64 = width - 6,
        inner_h: i64 = height - 6,
        span: i64 = if horizontal { inner_w } else { inner_h },
        thick: i64 = if horizontal { inner_h } else { inner_w },
        glow: u32 = if gold { rgb(255, 214, 96) } else if boss { rgb(255, 74, 96) } else { rgb(82, 220, 236) },
        leaf_face: u32 = if gold { rgb(138, 98, 34) } else if boss { rgb(18, 12, 22) } else { rgb(48, 64, 102) }
    };
    // Two leaves meet at the centre while closed and retract into the wall
    // as the door opens, leaving both visible at the sides of the opening.
    let {
        half: i64 = span / 2,
        stub: i64 = 14,
        leaf_len: i64 = half - (half - stub) * progress / 255,
        gap: i64 = span - leaf_len * 2,
        far_x: i64 = inner_x + inner_w - leaf_len,
        far_y: i64 = inner_y + inner_h - leaf_len,
        mid_y: i64 = inner_y + inner_h / 2,
        mid_x: i64 = inner_x + inner_w / 2
    };
    if open && gap > 0 {
        let {
            gap_x: i64 = if horizontal { inner_x + leaf_len } else { inner_x },
            gap_y: i64 = if horizontal { inner_y } else { inner_y + leaf_len },
            gap_w: i64 = if horizontal { gap } else { inner_w },
            gap_h: i64 = if horizontal { inner_h } else { gap }
        };
        app.fill_rect(gap_x, gap_y, gap_w, gap_h, mix(glow, face, 0.22));
    }
    if horizontal {
        app.{
            fill_rect(inner_x, inner_y, leaf_len, thick, leaf_face),
            fill_rect(far_x, inner_y, leaf_len, thick, leaf_face),
            fill_rect(inner_x + leaf_len - 3, inner_y, 3, thick, trim),
            fill_rect(far_x, inner_y, 3, thick, trim),
            fill_circle(inner_x + leaf_len / 2, mid_y, 3, trim),
            fill_circle(far_x + leaf_len / 2, mid_y, 3, trim),
        }
    } else {
        app.{
            fill_rect(inner_x, inner_y, thick, leaf_len, leaf_face),
            fill_rect(inner_x, far_y, thick, leaf_len, leaf_face),
            fill_rect(inner_x, inner_y + leaf_len - 3, thick, 3, trim),
            fill_rect(inner_x, far_y, thick, 3, trim),
            fill_circle(mid_x, inner_y + leaf_len / 2, 3, trim),
            fill_circle(mid_x, far_y + leaf_len / 2, 3, trim),
        }
    }
    app.line(x, y, x + width, y, mix(trim, rgb(255, 255, 255), 0.28));
}

pub fn draw_doors(app: &mut App, w: &World) {
    let {top: i64 = (WIDTH - DOOR_SPAN) / 2, side: i64 = (HEIGHT - DOOR_SPAN) / 2};
    if room_has_door(w, 0, -1) {
        draw_door(app, top, 0, DOOR_SPAN, ROOM_WALL, door_state(w, 0, -1));
    }
    if room_has_door(w, 0, 1) {
        draw_door(app, top, HEIGHT - ROOM_WALL, DOOR_SPAN, ROOM_WALL, door_state(w, 0, 1));
    }
    if room_has_door(w, -1, 0) {
        draw_door(app, 0, side, ROOM_WALL, DOOR_SPAN, door_state(w, -1, 0));
    }
    if room_has_door(w, 1, 0) {
        draw_door(app, WIDTH - ROOM_WALL, side, ROOM_WALL, DOOR_SPAN, door_state(w, 1, 0));
    }
}

pub fn draw_chest(app: &mut App, w: &World) {
    if current_room_type(w) != ROOM_ARTILLERY {
        ret
    }
    let {cx: i64 = w.chest_x as i64, cy: i64 = w.chest_y as i64};
    // Vertical ramp plus a top highlight: a cheap painted-metal stand-in for
    // a material shader.
    var chest_band: i64 = 0;
    while chest_band < 7 {
        let chest_t: f64 = chest_band as f64 / 6.0;
        app.fill_rect(cx - 22,
            cy - 14 + chest_band * 4,
            44,
            4,
            mix(rgb(38, 22, 10), rgb(150, 98, 46), chest_t));
        chest_band += 1;
    }
    app.{
        fill_rect(cx - 20, cy - 12, 40, 2, rgb(196, 140, 68)),
        rect(cx - 22, cy - 14, 44, 28, rgb(240, 190, 90)),
    }
    if w.chest_open {
        // Open lid over a dark, visibly empty interior.
        app.{
            fill_rect(cx - 20, cy - 26, 40, 12, rgb(58, 36, 16)),
            rect(cx - 20, cy - 26, 40, 12, rgb(240, 190, 90)),
            fill_rect(cx - 17, cy - 10, 34, 17, rgb(8, 6, 14)),
            rect(cx - 17, cy - 10, 34, 17, rgb(120, 86, 40)),
            text_size(1),
            text_centered(WIDTH / 2, cy + 28, "EMPTY", rgb(150, 140, 140)),
        }
    } else {
        app.{
            fill_rect(cx - 20, cy - 10, 40, 8, rgb(140, 90, 42)),
            fill_rect(cx - 4, cy - 2, 8, 8, rgb(255, 220, 120)),
        }
        let {
            chest_dx: f64 = w.player_x - w.chest_x,
            chest_dy: f64 = w.player_y - w.chest_y,
            chest_near: bool = chest_dx * chest_dx + chest_dy * chest_dy < 58.0 * 58.0
        };
        if chest_near {
            app.{
                text_size(1),
                text_centered(WIDTH / 2, cy + 28, "E OPEN CHEST", rgb(255, 230, 160)),
            }
        }
    }
}

// One ammo pack on the counter: a boxed stack with the rounds showing.
pub fn draw_ammo_pack(app: &mut App, x: i64, y: i64, medium: bool) {
    var {
        face: u32 = rgb(62, 24, 28),
        edge: u32 = rgb(255, 130, 120),
        tint_a: u32 = rgb(255, 120, 90),
        tint_b: u32 = rgb(255, 200, 120)
    };
    if medium {
        face = rgb(62, 46, 18);
        edge = rgb(255, 214, 110);
        tint_a = rgb(255, 210, 90);
        tint_b = rgb(255, 244, 170);
    }
    app.{
        fill_rect(x, y, 26, 18, face),
        rect(x, y, 26, 18, edge),
        fill_rect(x + 6, y + 6, 5, 12, tint_a),
        fill_rect(x + 13, y + 6, 5, 12, tint_b),
    }
}

// The shopkeeper behind the counter. (fx, fy) points from the room toward
// the wall behind the stall, so the head and hair face that side.
pub fn draw_shopkeeper(app: &mut App, bx: i64, by: i64, fx: i64, fy: i64) {
    let {
        hx: i64 = bx + fx * 20,
        hy: i64 = by + fy * 20,
        hair_x: i64 = hx + fx * 5,
        hair_y: i64 = hy + fy * 5,
        eye_x: i64 = hx - fx * 2,
        eye_y: i64 = hy - fy * 2,
        side_x: i64 = -fy,
        side_y: i64 = fx
    };
    app.{
        fill_circle(bx, by, 21, rgb(30, 58, 70)),
        fill_circle(bx, by, 15, rgb(84, 148, 160)),
        fill_circle(hair_x, hair_y, 11, rgb(20, 40, 50)),
        fill_circle(hx, hy, 10, rgb(232, 198, 168)),
        fill_circle(eye_x - side_x * 4, eye_y - side_y * 4, 2, rgb(24, 34, 40)),
        fill_circle(eye_x + side_x * 4, eye_y + side_y * 4, 2, rgb(24, 34, 40)),
    }
}

fn draw_shop_ware(app: &mut App, w: &World, ware: i64, cx: i64, cy: i64) {
    match ware {
        0 => draw_heart(app, cx - 6, cy - 6, true),
        1 => draw_ammo_pack(app, cx - 13, cy - 9, true),
        2 => draw_ammo_pack(app, cx - 13, cy - 9, false),
        _ => draw_card_icon_small(app, w.shop_card[ware - 3], cx, cy),
    };
}

// The shop room: the counter spans the whole width or height of the room
// against a door-free wall. The shopkeeper stands behind it toward the wall,
// and the day's wares sit along the tabletop: heart, both ammo packs, cards.
pub fn draw_shop_room(app: &mut App, w: &World) {
    if current_room_type(w) != ROOM_SHOP {
        ret
    }
    let rx, ry, rw, rh = shop_table_rect(w);
    let {
        tx: i64 = rx as i64,
        ty: i64 = ry as i64,
        tw: i64 = rw as i64,
        th: i64 = rh as i64,
        wall: i64 = shop_wall(w),
        vertical: bool = wall == 2 || wall == 3
    };
    let {cx: i64 = tx + tw / 2, cy: i64 = ty + th / 2};
    // The keeper moves behind the counter and centers in the strip between
    // the counter and the wall for each wall.
    var {
        keeper_x: i64 = WIDTH / 2,
        keeper_y: i64 = (ROOM_WALL + ty) / 2,
        face_x: i64 = 0,
        face_y: i64 = -1
    };
    match wall {
        1 => {
            keeper_x = WIDTH / 2;
            keeper_y = (ty + th + HEIGHT - ROOM_WALL) / 2;
            face_x = 0;
            face_y = 1;
        },
        2 => {
            keeper_x = (ROOM_WALL + tx) / 2;
            keeper_y = HEIGHT / 2;
            face_x = -1;
            face_y = 0;
        },
        3 => {
            keeper_x = (tx + tw + WIDTH - ROOM_WALL) / 2;
            keeper_y = HEIGHT / 2;
            face_x = 1;
            face_y = 0;
        },
        _ => {},
    };
    draw_shopkeeper(app, keeper_x, keeper_y, face_x, face_y);
    app.{
        fill_rect(tx, ty, tw, th, rgb(74, 52, 34)),
        fill_rect(tx, ty, tw, 4, rgb(148, 108, 66)),
        fill_rect(tx, ty + th - 3, tw, 3, rgb(34, 24, 16)),
        rect(tx, ty, tw, th, rgb(196, 148, 88)),
    }
    var ware: i64 = 0;
    while ware < SHOP_WARES {
        var {ware_x: i64 = cx, ware_y: i64 = cy};
        if vertical {
            ware_x = tx + tw / 2;
            ware_y = HEIGHT / 2 + (ware * 2 - 5) * 40;
        } else {
            ware_x = WIDTH / 2 + (ware * 2 - 5) * 52;
            ware_y = ty + th / 2;
        }
        draw_shop_ware(app, w, ware, ware_x, ware_y);
        ware += 1;
    }
    if near_shop(w) {
        var {talk_x: i64 = cx, talk_y: i64 = ty + th + 26};
        match wall {
            1 => {
                talk_x = cx;
                talk_y = ty - 32;
            },
            2 => {
                talk_x = tx + tw + 48;
                talk_y = HEIGHT / 2 - 6;
            },
            3 => {
                talk_x = tx - 48;
                talk_y = HEIGHT / 2 - 6;
            },
            _ => {},
        };
        app.{
            text_size(1),
            text_centered(talk_x, talk_y, "E TALK", rgb(255, 230, 160)),
        }
    }
}

// Camera pan between rooms: the previous room slides out through the door the
// player used while the new room slides in from the opposite edge.
pub fn draw_room_transition(app: &mut App, w: &World) {
    if w.room_transition <= 0.0 {
        ret
    }
    let {
        progress: f64 = 1.0 - w.room_transition / ROOM_TRANSITION_TIME,
        clamped: f64 = if progress < 0.0 { 0.0 } else if progress > 1.0 { 1.0 } else { progress },
        eased: f64 = clamped * clamped * (3.0 - 2.0 * clamped)
    };
    let {width: f64 = WIDTH as f64, height: f64 = HEIGHT as f64, travel: f64 = 1.0 - eased};
    var {old_x: i64 = 0, old_y: i64 = 0, new_x: i64 = 0, new_y: i64 = 0};
    if w.transition_dx > 0 {
        old_x = -(width * eased) as i64;
        new_x = (width * travel) as i64;
    } else if w.transition_dx < 0 {
        old_x = (width * eased) as i64;
        new_x = -(width * travel) as i64;
    } else if w.transition_dy > 0 {
        old_y = -(height * eased) as i64;
        new_y = (height * travel) as i64;
    } else if w.transition_dy < 0 {
        old_y = (height * eased) as i64;
        new_y = -(height * travel) as i64;
    }
    slide_frame(app, old_x, old_y, new_x, new_y, rgb(4, 8, 22));
}

pub fn draw_play(w: &mut World, app: &mut App) {
    // --- Playing draw ----------------------------------------------
    app.gradient(rgb(6, 9, 26), rgb(16, 14, 44));
    if w.card_active {
        draw_card_choices(app, w);
        draw_pause_menu(app, w);
        ret;
    }
    draw_stars(app, &w.star_x, &w.star_y, &w.star_phase);
    var grid_x: i64 = 0;
    while grid_x <= WIDTH {
        app.line(grid_x, 0, grid_x, HEIGHT, rgb(14, 20, 44));
        grid_x += 80;
    }
    var grid_y: i64 = 0;
    while grid_y <= HEIGHT {
        app.line(0, grid_y, WIDTH, grid_y, rgb(14, 20, 44));
        grid_y += 80;
    }

    draw_room_walls(app);
    draw_doors(app, w);

    // Ammo drops.
    var draw_orb: i64 = 0;
    while draw_orb < ORB_COUNT {
        if w.orb_life[draw_orb] > 0.0 {
            let {
                bob: f64 = sin(app.time * 2.2 + w.orb_phase[draw_orb]) * 4.0,
                draw_x: i64 = w.orb_x[draw_orb] as i64,
                draw_y: i64 = (w.orb_y[draw_orb] + bob) as i64,
                stats: OrbStats = orb_stats(w.orb_kind[draw_orb])
            };
            app.{
                fill_circle(draw_x, draw_y, stats.radius + 5, mix(stats.color, rgb(0, 0, 0), 0.62)),
                fill_circle(draw_x, draw_y, stats.radius, stats.color),
                fill_circle(draw_x, draw_y, 3, rgb(255, 255, 255)),
            }
            if draw_orb == w.hover_orb {
                let hover_ring: i64 = stats.radius + 6 + (sin(app.time * 8.0) * 2.0) as i64;
                app.{
                    circle(draw_x, draw_y, hover_ring, rgb(255, 255, 255)),
                    text_size(1),
                }
                app.number(draw_x - 6,
                    draw_y - stats.radius - 18,
                    w.orb_amount[draw_orb],
                    rgb(255, 255, 255),
                    1);
            }
        }
        draw_orb += 1;
    }
    // Coins: a small gold disc with its value, distinct from ammo orbs.
    var draw_coin: i64 = 0;
    while draw_coin < ORB_COUNT {
        if w.coin_on[draw_coin] {
            let {
                coin_bob: f64 = (sin((app.time * 3.1 + draw_coin as f64))) * 2.5,
                coin_px: i64 = w.coin_x[draw_coin] as i64,
                coin_py: i64 = (w.coin_y[draw_coin] + coin_bob) as i64
            };
            app.{
                fill_circle(coin_px, coin_py, 8, rgb(92, 58, 12)),
                fill_circle(coin_px, coin_py, 6, rgb(255, 194, 64)),
                fill_circle(coin_px, coin_py, 3, rgb(255, 244, 170)),
                text_size(1),
                number(coin_px - 3, coin_py - 20, w.coin_amount[draw_coin], rgb(255, 236, 150), 1),
            }
        }
        draw_coin += 1;
    }
    draw_chest(app, w);
    draw_shop_room(app, w);

    // Heart pickup from the last cleared wave.
    if w.heart_active {
        let heart_bob: f64 = sin(app.time * 3.0) * 3.0;
        draw_heart(app, w.heart_x as i64 - 6, (w.heart_y + heart_bob) as i64 - 6, true);
        let heart_ring: i64 = 16 + (sin(app.time * 5.0) * 2.0) as i64;
        app.circle(w.heart_x as i64,
            (w.heart_y + heart_bob) as i64,
            heart_ring,
            rgb(255, 160, 190));
    }

    draw_particles(app, &w.particle_x, &w.particle_y, &w.particle_life, &w.particle_tint);

    // Meteor warnings: a pulsing target ring before the impact.
    var meteor_draw: i64 = 0;
    while meteor_draw < METEOR_COUNT {
        if w.meteor_active[meteor_draw] {
            let meteor_pulse: i64 = 20 + (app.time * 18.0) as i64 % 18;
            app.circle(w.meteor_x[meteor_draw] as i64,
                w.meteor_y[meteor_draw] as i64,
                meteor_pulse,
                rgb(255, 140, 80));
            app.fill_circle(w.meteor_x[meteor_draw] as i64,
                w.meteor_y[meteor_draw] as i64,
                6,
                rgb(255, 210, 120));
        }
        meteor_draw += 1;
    }

    draw_shields(app, &w.wall_x, &w.wall_y, &w.wall_health, &w.wall_life);

    var db_i: i64 = 0;
    while db_i < BULLET_COUNT {
        if w.bullet_life[db_i] > 0.0 {
            let {
                bx: i64 = w.bullet_x[db_i] as i64,
                by: i64 = w.bullet_y[db_i] as i64,
                bs: WeaponStats = gun_stats(w, w.bullet_weapon[db_i]),
                bullet_color: u32 = if w.shock_weapon && w.bullet_weapon[db_i] == 0 { rgb(150, 240, 255) } else { bs.color }
            };
            // A speed-scaled streak makes bullet-speed upgrades readable.
            let shot_speed_now: f64 = sqrt(w.bullet_vx[db_i] * w.bullet_vx[db_i] + w.bullet_vy[db_i] * w.bullet_vy[db_i]);
            if shot_speed_now > 1.0 {
                var trail: i64 = (shot_speed_now * 0.045) as i64;
                trail = if trail < 4 { 4 } else { trail };
                trail = if trail > 40 { 40 } else { trail };
                let {
                    tail_x: i64 = (w.bullet_x[db_i] - w.bullet_vx[db_i] / shot_speed_now * trail as f64) as i64,
                    tail_y: i64 = (w.bullet_y[db_i] - w.bullet_vy[db_i] / shot_speed_now * trail as f64) as i64
                };
                app.line(tail_x, tail_y, bx, by, mix(bullet_color, rgb(3, 4, 14), 0.45));
            }
            app.{
                fill_circle(bx, by, bs.radius + 3, mix(bullet_color, rgb(3, 4, 14), 0.45)),
                fill_circle(bx, by, bs.radius + 1, bullet_color),
                fill_circle(bx, by, bs.radius, rgb(255, 255, 255)),
            }
        }
        db_i += 1;
    }

    draw_enemy_bullets(app, &w.eb_x, &w.eb_y, &w.eb_life);

    // Enemies, health bars and the hover reading.
    var draw_enemy: i64 = 0;
    while draw_enemy < ENEMY_COUNT {
        if w.enemy_alive[draw_enemy] {
            let {
                ex: i64 = w.enemy_x[draw_enemy] as i64,
                ey: i64 = w.enemy_y[draw_enemy] as i64,
                kind_value: i64 = w.enemy_kind[draw_enemy],
                radius: i64 = enemy_radius_for(kind_value),
                breathe: i64 = radius + (sin(app.time * 5.0 + draw_enemy as f64) * 2.0) as i64
            };
            // Mage warning: a pulsing ring at the exact arrival point, plus a
            // faint tether, so the player can step out of the burst.
            if kind_value == KIND_MAGE && w.enemy_warp_timer[draw_enemy] > 0.0 {
                let {
                    wx: i64 = w.enemy_warp_x[draw_enemy] as i64,
                    wy: i64 = w.enemy_warp_y[draw_enemy] as i64,
                    progress: f64 = 1.0 - w.enemy_warp_timer[draw_enemy] / 0.85,
                    pulse: i64 = (sin(app.time * 18.0) * 2.0) as i64
                };
                app.{
                    line(ex, ey, wx, wy, rgb(90, 52, 140)),
                    fill_circle(wx, wy, 21 + pulse, rgb(46, 22, 74)),
                    circle(wx, wy, 23 + pulse, rgb(235, 180, 255)),
                    circle(wx, wy, 18 + pulse, rgb(120, 210, 255)),
                    circle(wx, wy, (22.0 - progress * 12.0) as i64, rgb(255, 235, 255)),
                    line(wx - 12, wy, wx + 12, wy, rgb(255, 245, 255)),
                    line(wx, wy - 12, wx, wy + 12, rgb(255, 245, 255)),
                }
            }
            let base_body: u32 = match kind_value {
                KIND_SPLITTER => SPLITTER_COLOR,
                KIND_SUICIDE => SUICIDE_COLOR,
                KIND_CHARGER => rgb(255, 120, 60),
                KIND_CROSS => rgb(90, 200, 255),
                KIND_SPAWNER => rgb(170, 110, 255),
                KIND_SNIPER => rgb(120, 255, 170),
                KIND_PACK => rgb(255, 90, 140),
                KIND_BEAM => rgb(255, 230, 120),
                KIND_MAGE => rgb(200, 140, 255),
                KIND_WISP => rgb(120, 255, 240),
                _ => ENEMY_COLOR,
            };
            let body: u32 = if w.enemy_flash[draw_enemy] > 0.0 { rgb(255, 245, 200) } else { base_body };
            app.{
                fill_circle(ex, ey, breathe + 8, ENEMY_DARK),
                fill_circle(ex, ey, breathe, body),
                fill_circle(ex, ey, 5, rgb(255, 220, 255)),
                circle(ex, ey, breathe + 3, mix(body, rgb(255, 255, 255), 0.45)),
            }
            if w.enemy_charge[draw_enemy] > 0.0 {
                let shock_jitter: i64 = (sin(app.time * 48.0 + draw_enemy as f64) * 4.0) as i64;
                app.circle(ex, ey, breathe + 6, rgb(140, 240, 255));
                app.line(ex - breathe - 4,
                    ey - 6,
                    ex - breathe / 2,
                    ey - 6 + shock_jitter,
                    rgb(140, 240, 255));
                app.line(ex + breathe + 4,
                    ey + 6,
                    ex + breathe / 2,
                    ey + 6 - shock_jitter,
                    rgb(140, 240, 255));
            }
            let {
                bar_width: i64 = 44,
                bar_x: i64 = ex - bar_width / 2,
                bar_y: i64 = ey - breathe - 14,
                raw_bar_fill: i64 = bar_width * w.enemy_health[draw_enemy] / w.enemy_max[draw_enemy],
                bar_fill: i64 = if raw_bar_fill < 0 { 0 } else { raw_bar_fill }
            };
            app.{
                fill_rect(bar_x, bar_y, bar_width, 5, rgb(30, 20, 44)),
                fill_rect(bar_x, bar_y, bar_fill, 5, rgb(220, 80, 200)),
                rect(bar_x - 1, bar_y - 1, bar_width + 2, 7, rgb(120, 70, 140)),
            }
            if app.hovered(ex - radius, ey - radius, radius * 2, radius * 2) {
                app.{
                    text_size(1),
                    number(ex - 12, bar_y - 14, w.enemy_health[draw_enemy], rgb(255, 255, 255), 1),
                    text(ex + 6, bar_y - 14, "HP", rgb(255, 200, 230)),
                }
            }
        }
        draw_enemy += 1;
    }

    // Laser telegraphs and beams.
    var laser_draw: i64 = 0;
    while laser_draw < LASER_COUNT {
        match w.laser_phase[laser_draw] {
            1 => {
                app.line(0,
                    w.laser_y[laser_draw] as i64,
                    WIDTH,
                    w.laser_y[laser_draw] as i64,
                    rgb(255, 60, 80));
            },
            2 => {
                app.{
                    fill_rect(0, w.laser_y[laser_draw] as i64 - 10, WIDTH, 20, rgb(255, 70, 110)),
                    fill_rect(0, w.laser_y[laser_draw] as i64 - 3, WIDTH, 6, rgb(255, 240, 250)),
                }
            },
            _ => {},
        }
        laser_draw += 1;
    }

    // Beam casters telegraph a line, then fire along it.
    var beam_draw: i64 = 0;
    while beam_draw < ENEMY_COUNT {
        if w.enemy_alive[beam_draw] {
            let beam_state: i64 = if w.enemy_beam_charge[beam_draw] > 0.0 { 1 } else if w.enemy_beam_life[beam_draw] > 0.0 { 2 } else { 0 };
            match beam_state {
                1 => {
                    app.line(0,
                        w.enemy_beam_y[beam_draw] as i64,
                        WIDTH,
                        w.enemy_beam_y[beam_draw] as i64,
                        rgb(255, 230, 120));
                },
                2 => {
                    app.fill_rect(0,
                        w.enemy_beam_y[beam_draw] as i64 - 6,
                        WIDTH,
                        12,
                        rgb(255, 240, 150));
                    app.fill_rect(0,
                        w.enemy_beam_y[beam_draw] as i64 - 2,
                        WIDTH,
                        4,
                        rgb(255, 255, 240));
                },
                _ => {},
            };
        }
        beam_draw += 1;
    }

    if w.reload_timer > 0.0 {
        let reload_ratio: f64 = 1.0 - w.reload_timer / RELOAD_TIME;
        app.fill_rect(w.player_x as i64 - 24, w.player_y as i64 - 32, 48, 5, rgb(20, 30, 42));
        app.fill_rect(w.player_x as i64 - 24,
            w.player_y as i64 - 32,
            (48.0 * reload_ratio) as i64,
            5,
            rgb(120, 220, 255));
        app.text_size(1);
        app.text_centered(w.player_x as i64,
            w.player_y as i64 - 46,
            "RELOADING",
            rgb(180, 230, 255));
    } else if w.mag[w.weapon] <= 0 {
        let {
            can_reload: bool = ammo_is_infinite(w.weapon),
            reload_label: &str = if can_reload { "R RELOAD" } else { "OUT OF AMMO" }
        };
        app.text_size(1);
        app.text_centered(w.player_x as i64,
            w.player_y as i64 - 38,
            reload_label,
            rgb(255, 180, 120));
    }

    if w.pulse_life > 0.0 {
        let ring: i64 = ((1.0 - w.pulse_life / 0.5) * SONAR_RADIUS) as i64;
        app.{
            circle(w.pulse_x as i64, w.pulse_y as i64, ring, rgb(120, 220, 255)),
            circle(w.pulse_x as i64, w.pulse_y as i64, ring + 2, rgb(40, 90, 140)),
        }
    }

    draw_aim(app, w);
    draw_player(app, w);
    // Save a world-only frame for the room pan. It is frozen while the
    // transition runs, and the HUD is drawn after the slide so it stays put.
    if w.room_transition <= 0.0 {
        capture_frame(app);
    }
    draw_room_transition(app, w);
    draw_hud_top(app, w);
    draw_hud_slots(app, w);
    draw_minimap(app, w);
    draw_owned_cards(app, w);
    draw_card_fx(app, w);

    // The reset bar stays hidden during the first second of the hold.
    if w.reset_hold > 1.0 {
        var reset_ratio: f64 = (w.reset_hold - 1.0) / (RESET_HOLD_TIME - 1.0);
        reset_ratio = clamp_f64(reset_ratio, 0.0, 1.0);
        app.{
            text_size(1),
            text_centered(WIDTH / 2, HEIGHT - 48, "HOLD R TO RESET", rgb(255, 200, 140)),
            fill_rect(WIDTH / 2 - 100, HEIGHT - 32, 200, 8, rgb(34, 26, 36)),
            fill_rect(WIDTH / 2 - 100, HEIGHT - 32, (200.0 * reset_ratio) as i64, 8, rgb(255, 150, 90)),
        }
    }

    // Only the boss room freezes the action behind GET READY.
    if !w.wave_active && w.wave_prep > 0.0 && !w.paused {
        // Only a slight dim, so the frozen boss stays visible behind the card.
        app.{
            overlay(rgb(4, 6, 20), 22),
            text_size(4),
            text_centered(WIDTH / 2, HEIGHT / 2 - 90, "BOSS ROOM", rgb(255, 140, 190)),
            text_size(2),
            text_centered(WIDTH / 2, HEIGHT / 2 - 30, "GET READY", rgb(220, 225, 245)),
        }
    }

    draw_pause_menu(app, w);
    if w.shop_active {
        draw_shop(app, w);
    }
}

// Draw the title screen: controls, audio levels, FPS cap and entry buttons.
