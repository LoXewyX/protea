// Full-screen scenes outside the live world: menu, pause, victory, the
// card codex and the card offer overlay.

use std::{gfx::{mix, rgb}, math::{cos, sin}};

use game::{
    ACTION_ACCEPT,
    ACTION_CANCEL,
    ACTION_DOWN,
    ACTION_FIRE_DOWN,
    ACTION_FIRE_LEFT,
    ACTION_FIRE_RIGHT,
    ACTION_FIRE_UP,
    ACTION_LEFT,
    ACTION_MENU,
    ACTION_QUIT,
    ACTION_RETRY,
    ACTION_RIGHT,
    ACTION_UP,
    ACTION_USE,
    ACTION_WEAPON_1,
    ACTION_WEAPON_2,
    ACTION_WEAPON_3,
    App,
    SCENE_MENU,
    SCENE_PLAY,
    number_width,
    text_width,
};

use orb_drift::{
    core::{
        HEIGHT,
        WIDTH,
        card_cost_kind,
        CARD_COUNT,
        card_rarity,
        card_sell_price,
        RARITY_MYTHIC,
        RESET_HOLD_TIME,
        SCENE_CODEX,
        SCENE_MUSIC,
        SHOP_WARES,
        ware_price,
        World,
    },
    framework::audio,
    framework::ui::{
        button_clicked,
        button_hovered,
        button_sized,
        draw_heart,
        draw_number_stroked,
        draw_refresh_icon,
        draw_stars,
        draw_volume_row,
    },
    sim::cards::{
        card_affordable,
        card_at,
        card_category,
        card_cost_text,
        card_desc,
        CARD_HEIGHT,
        card_rarity_name,
        card_title,
        CARD_TOP,
        card_type_name,
        CARD_WIDTH,
        card_x_for,
        choose_card,
        draw_card_icon,
        draw_card_icon_small,
        rarity_color,
    },
    sim::combat::roll_offer,
    sim::session::start_run,
    sim::shop::{
        buy_ware,
        sell_card,
        shop_line,
    },
};

const {
    CODEX_PANEL_WIDTH: i64 = 336,
    CODEX_PANEL_HEADER: i64 = 36,
    CODEX_PANEL_PAD: i64 = 6,
    CODEX_CELL_WIDTH: i64 = 166,
    CODEX_CELL_HEIGHT: i64 = 44
};

fn codex_panel_height(category: i64) -> i64 {
    var {count: i64 = 0, card: i64 = 0};
    while card < CARD_COUNT {
        if card |> card_category() == category {
            count += 1
        }
        card += 1;
    }
    let rows: i64 = (count + 1) / 2;
    CODEX_PANEL_HEADER + rows * CODEX_CELL_HEIGHT + CODEX_PANEL_PAD
}

fn codex_category_color(category: i64) -> u32 {
    ret match category {
        0 => 255 |> rgb(150, 96),
        1 => 255 |> rgb(214, 110),
        2 => 126 |> rgb(236, 168),
        _ => 150 |> rgb(190, 255),
    };
}

// One sticker: icon on the left, name and rarity on the right. The rarity tint
// on the frame keeps the tier readable without a separate text column.
fn draw_codex_card(app: &mut App, card: i64, x: i64, y: i64) {
    let {rarity: i64 = card |> card_rarity(), accent: u32 = rarity |> rarity_color()};
    app.{
        x |> fill_rect(y + 2, 154, 40, 9 |> rgb(12, 26)),
        x |> rect(y + 2, 154, 40, accent |> mix(10 |> rgb(12, 26), 0.55)),
        x |> fill_rect(y + 2, 3, 40, accent),
    }
    app |> draw_card_icon_small(card, x + 24, y + 22);
    app.{
        1 |> text_size(),
        x + 48 |> text(y + 7, card |> card_title(), 228 |> rgb(238, 252)),
        x + 48 |> text(y + 19, rarity |> card_rarity_name(), accent),
        x + 48 |> text(y + 30, card |> card_type_name(), 120 |> rgb(140, 175)),
    }
}

fn draw_codex_panel(app: &mut App, title: &str, category: i64, x: i64, y: i64) {
    let {
        accent: u32 = category |> codex_category_color(),
        height: i64 = category |> codex_panel_height()
    };
    app.{
        x |> fill_rect(y, CODEX_PANEL_WIDTH, height, 12 |> rgb(16, 34)),
        x |> rect(y, CODEX_PANEL_WIDTH, height, accent |> mix(10 |> rgb(12, 26), 0.4)),
        x |> fill_rect(y, CODEX_PANEL_WIDTH, 2, accent),
        2 |> text_size(),
        x + 12 |> text(y + 10, title, accent),
        1 |> text_size(),
        x + 12 |> line(y + 32, x + CODEX_PANEL_WIDTH - 12, y + 32, accent |> mix(10 |> rgb(12, 26), 0.6)),
    }
    var {slot: i64 = 0, card: i64 = 0};
    while card < CARD_COUNT {
        if card |> card_category() == category {
            let {column: i64 = slot % 2, row: i64 = slot / 2};
            app |> draw_codex_card(card,
                x + 8 + column * CODEX_CELL_WIDTH,
                y + CODEX_PANEL_HEADER + row * CODEX_CELL_HEIGHT);
            slot += 1;
        }
        card += 1;
    }
}

// The codex is an album: four category panels, each holding its stickers with
// their icons, so the collection reads at a glance instead of a name list. A
// scrollbar appears when the two columns are taller than the album viewport.
pub fn draw_codex(app: &mut App, w: &mut World) {
    app.gradient(rgb(10, 30, 58), rgb(12, 46, 72));
    let {
        left: i64 = (WIDTH - (CODEX_PANEL_WIDTH * 2 + 24)) / 2,
        right: i64 = left + CODEX_PANEL_WIDTH + 24,
        top: i64 = 104,
        view_bottom: i64 = HEIGHT - 80,
        view_height: i64 = view_bottom - top,
        gap: i64 = 12,
        weapons_h: i64 = 0 |> codex_panel_height(),
        mods_h: i64 = 1 |> codex_panel_height(),
        survival_h: i64 = 2 |> codex_panel_height(),
        utility_h: i64 = 3 |> codex_panel_height(),
        survival_y: i64 = top + weapons_h + gap,
        utility_y: i64 = top + mods_h + gap,
        left_bottom: i64 = survival_y + survival_h,
        right_bottom: i64 = utility_y + utility_h,
        content_bottom: i64 = if left_bottom > right_bottom { left_bottom } else { right_bottom },
        content_height: i64 = content_bottom - top,
        max_scroll: f64 = if content_bottom > view_bottom { (content_bottom - view_bottom) as f64 } else { 0.0 }
    };
    let {
        bar_x: i64 = WIDTH - 28,
        bar_width: i64 = 14,
        bar_hover: bool = app.hovered(bar_x - 8, top, bar_width + 16, view_height)
    };
    var thumb_height: i64 = view_height;
    if content_height > 0 && content_height > view_height {
        thumb_height = view_height * view_height / content_height
    }
    if thumb_height < 36 {
        thumb_height = 36
    }
    if max_scroll > 0.0 {
        if app.just_pressed(ACTION_UP) {
            w.codex_scroll -= 56.0
        }
        if app.just_pressed(ACTION_DOWN) {
            w.codex_scroll += 56.0
        }
        if app.input.mouse_down && (w.codex_drag || bar_hover) {
            w.codex_drag = true;
            let {
                track_height: i64 = view_height - thumb_height,
                denominator: f64 = if track_height > 0 { track_height as f64 } else { 1.0 }
            };
            var ratio: f64 = ((app.input.mouse_y - top - thumb_height / 2) as f64) / denominator;
            ratio = if ratio < 0.0 { 0.0 } else if ratio > 1.0 { 1.0 } else { ratio };
            w.codex_scroll = ratio * max_scroll;
        } else {
            w.codex_drag = false
        }
        if w.codex_scroll < 0.0 {
            w.codex_scroll = 0.0
        }
        if w.codex_scroll > max_scroll {
            w.codex_scroll = max_scroll
        }
    } else {
        w.codex_scroll = 0.0;
        w.codex_drag = false;
    }
    let scroll_offset: i64 = w.codex_scroll as i64;
    app |> draw_codex_panel("WEAPONS", 0, left, top - scroll_offset);
    app |> draw_codex_panel("GUN MODS + AMMO", 1, right, top - scroll_offset);
    app |> draw_codex_panel("SURVIVAL", 2, left, survival_y - scroll_offset);
    app |> draw_codex_panel("UTILITY", 3, right, utility_y - scroll_offset);
    // Cover the scrolled-away strips above and below the album viewport, then
    // redraw the title and the bottom control row above them.
    if max_scroll > 0.0 {
        app.{
            fill_rect(0, 0, WIDTH, top, rgb(10, 30, 58)),
            fill_rect(0, view_bottom, WIDTH, HEIGHT - view_bottom, rgb(12, 46, 72)),
        }
    }
    app.{
        3 |> text_size(),
        WIDTH / 2 |> text_centered(48, "CARD ALBUM", 255 |> rgb(230, 160)),
    }
    if max_scroll > 0.0 {
        let {
            scroll_track_height: i64 = view_height - thumb_height,
            thumb_y: i64 = top + ((scroll_track_height as f64) * (w.codex_scroll / max_scroll)) as i64
        };
        var thumb_color: u32 = 100 |> rgb(190, 230);
        if w.codex_drag || bar_hover {
            thumb_color = 170 |> rgb(240, 255);
        }
        app.{
            bar_x |> fill_rect(top, bar_width, view_height, 18 |> rgb(22, 38)),
            bar_x |> rect(top, bar_width, view_height, 50 |> rgb(76, 112)),
            bar_x + 2 |> fill_rect(thumb_y, bar_width - 4, thumb_height, thumb_color),
        }
    }
    app.text_size(2);
    let back_flags: i64 = app |> button_sized(WIDTH / 2, HEIGHT - 56, "BACK", 160);
    if back_flags |> button_clicked() || app.just_pressed(ACTION_ACCEPT) || app.just_pressed(ACTION_CANCEL) || app.just_pressed(ACTION_QUIT) {
        app.go_to(if w.resume_codex { SCENE_PLAY } else { SCENE_MENU });
    }
}

// One path for every reroll input: mouse button or R. Returns false when the
// chest has no rerolls left, so callers can leave the offer untouched.
fn try_reroll(w: &mut World, app: &mut App) -> bool {
    if w.card_rerolls <= 0 {
        ret false
    }
    w.card_rerolls -= 1;
    w |> roll_offer();
    app |> audio::sfx(audio::UI_CARD_REROLL);
    w.menu_hot = -1;
    true
}

pub fn draw_card_choices(app: &mut App, w: &mut World) {
    app.overlay(rgb(4, 6, 20), 165);
    if w.card_level_up {
        // A slow fan of light rays behind the offer marks the level-up moment.
        let level_pulse: f64 = (app.time * 5.0 |> sin()) * 0.5 + 0.5;
        let ray_color: u32 = mix(120 |> rgb(240, 170),
            0.35 + level_pulse * 0.35) <| rgb(70,
            46) <| 24;
        var ray: i64 = 0;
        while ray < 12 {
            let angle: f64 = app.time * 0.7 + ray as f64 * 0.5235987755982988;
            app.line(((WIDTH / 2) as f64 + cos(angle) * 96.0) as i64,
                (286.0 + sin(angle) * 96.0) as i64,
                ((WIDTH / 2) as f64 + cos(angle) * 250.0) as i64,
                (286.0 + sin(angle) * 250.0) as i64,
                ray_color);
            ray += 1;
        }
        app.{
            WIDTH / 2 |> circle(286, 148 + (level_pulse * 10.0) as i64, 72 |> rgb(170, 116)),
            WIDTH / 2 |> circle(286, 214 + (level_pulse * 14.0) as i64, 40 |> rgb(96, 68)),
        }
    }
    app.text_size(2);
    let title_pulse: i64 = (sin(app.time * 7.0) * 8.0) as i64;
    app.{
        WIDTH / 2 |> text_centered(112, "LEVEL UP!", 42 |> rgb(90, 62)),
        WIDTH / 2 |> text_centered(110, "LEVEL UP!", 170 + title_pulse |> rgb(255, 200)),
        1 |> text_size(),
    }
    if w.card_notice > 0.0 {
        w.card_notice -= app.dt;
        app.text_centered(WIDTH / 2, HEIGHT - 86, "CANNOT AFFORD THAT CARD", rgb(255, 110, 120));
    }
    var row: i64 = 0;
    while row < 3 {
        let {
            x: i64 = row |> card_x_for(),
            cx: i64 = x + CARD_WIDTH / 2,
            hot: bool = app.hovered(x, CARD_TOP, CARD_WIDTH, CARD_HEIGHT) || w.card_focus == row
        };
        // One read of the offered card; every label and icon below reuses it.
        let {
            card_id: i64 = w.card_choice[row],
            rarity: i64 = card_id |> card_rarity(),
            accent: u32 = rarity |> rarity_color(),
            affordable: bool = w |> card_affordable(card_id)
        };
        var {
            face: u32 = 14 |> rgb(20, 40),
            edge: u32 = accent |> mix(10 |> rgb(12, 26), 0.45),
            number_color: u32 = accent
        };
        if hot {
            face = 24 |> rgb(40, 74);
            edge = accent;
            number_color = 255 |> rgb(255, 255);
        }
        if rarity == RARITY_MYTHIC {
            // A slow pulse marks the strongest card in the offer.
            let pulse: i64 = (sin(app.time * 4.0) * 3.0) as i64;
            app.rect(x - pulse - 2,
                CARD_TOP - pulse - 2,
                CARD_WIDTH + pulse * 2 + 4,
                CARD_HEIGHT + pulse * 2 + 4,
                mix(accent, rgb(6, 8, 18), 0.3));
        }
        // Painted face: a vertical ramp, a lit inner edge and a rarity glow
        // behind the icon make the offer read as a card, not a flat panel.
        app.fill_rect(x, CARD_TOP, CARD_WIDTH, CARD_HEIGHT, face);
        var face_band: i64 = 0;
        while face_band < 8 {
            let face_t: f64 = face_band as f64 / 7.0;
            app.fill_rect(x,
                CARD_TOP + face_band * (CARD_HEIGHT / 8),
                CARD_WIDTH,
                CARD_HEIGHT / 8 + 1,
                mix(face, rgb(4, 6, 20), 0.28 * (1.0 - face_t)));
            face_band += 1;
        }
        app.fill_rect(x + 2,
            CARD_TOP + 2,
            CARD_WIDTH - 4,
            2,
            mix(accent, rgb(255, 255, 255), 0.25));
        app.fill_rect(x + 2,
            CARD_TOP + CARD_HEIGHT - 3,
            CARD_WIDTH - 4,
            1,
            mix(edge, rgb(0, 0, 0), 0.35));
        app.{
            x |> rect(CARD_TOP, CARD_WIDTH, CARD_HEIGHT, edge),
            cx - (row + 1 |> number_width(3)) / 2 |> number(164, row + 1, number_color, 3),
            1 |> text_size(),
            cx |> text_centered(198, rarity |> card_rarity_name(), accent),
            x + 26 |> line(210, x + CARD_WIDTH - 26, 210, edge),
            2 |> text_size(),
            cx |> text_centered(220, card_id |> card_title(), 255 |> rgb(240, 200)),
        }
        app |> draw_card_icon(card_id, cx, 266);
        app.text_size(1);
        app.text_wrapped_centered(cx,
            304,
            card_desc(card_id),
            (CARD_WIDTH - 40) as f64,
            rgb(190, 205, 230));
        app.text_centered(cx, 412, card_type_name(card_id), mix(accent, rgb(140, 150, 180), 0.45));
        if card_id |> card_cost_kind() > 0 {
            let cost_label: &str = card_id |> card_cost_text();
            app.text_centered(cx,
                424,
                cost_label,
                if affordable { accent } else { rgb(255, 110, 120) });
        }
        row += 1;
    }
    // The offer stays frozen while the pause overlay is on top of it.
    if w.paused {
        w.menu_hot = -1;
        ret;
    }
    // A tap of R refreshes the three cards. Holding it still resets the run
    // below, so a player does not lose that escape hatch.
    if app.just_pressed(ACTION_RETRY) && w |> try_reroll(app) {
        ret
    }
    // Hold R here too: the chest is often where a bad build becomes obvious,
    // and the reset must stay reachable without a mouse.
    let cards_holding_reset: bool = app.down() & ACTION_RETRY != 0;
    if cards_holding_reset {
        w.reset_hold += app.dt;
        if w.reset_hold >= RESET_HOLD_TIME {
            w.reset_hold = 0.0;
            w.card_active = false;
            w |> start_run(app);
            app |> audio::sfx(audio::CARD_RESET);
            ret;
        }
    } else {
        w.reset_hold = 0.0
    }
    // Read the input after all drawing: `picked` would otherwise live across
    // these calls and can be clobbered by the current codegen.
    w.menu_hot = -1;
    let {
        go_left: bool = app.just_pressed(ACTION_LEFT) || app.just_pressed(ACTION_FIRE_LEFT),
        go_right: bool = app.just_pressed(ACTION_RIGHT) || app.just_pressed(ACTION_FIRE_RIGHT)
    };
    if go_left && w.card_focus > 0 {
        w.card_focus -= 1;
        app |> audio::sfx(audio::UI_MOVE);
    }
    if go_right && w.card_focus < 2 {
        w.card_focus += 1;
        app |> audio::sfx(audio::UI_MOVE);
    }
    if app.just_pressed(ACTION_ACCEPT) {
        w.menu_hot = w.card_focus
    }
    if app.just_pressed(ACTION_WEAPON_1) {
        w.card_focus = 0;
        w.menu_hot = 0;
    }
    if app.just_pressed(ACTION_WEAPON_2) {
        w.card_focus = 1;
        w.menu_hot = 1;
    }
    if app.just_pressed(ACTION_WEAPON_3) {
        w.card_focus = 2;
        w.menu_hot = 2;
    }
    // Rerolls work for both chest and level offers. Only a chest offer can
    // be closed; a level reward still requires picking one of the three.
    let {
        reroll_x: i64 = WIDTH - 92,
        reroll_y: i64 = 100,
        reroll_hot: bool = app.hovered(reroll_x, reroll_y, 76, 40)
    };
    var {
        reroll_face: u32 = 18 |> rgb(26, 52),
        reroll_edge: u32 = 70 |> rgb(96, 150),
        reroll_ink: u32 = 236 |> rgb(248, 255)
    };
    if w.card_rerolls <= 0 {
        reroll_face = 14 |> rgb(18, 32);
        reroll_edge = 46 |> rgb(56, 82);
        reroll_ink = 90 |> rgb(104, 132);
    } else if reroll_hot {
        reroll_face = 32 |> rgb(64, 110);
        reroll_edge = 150 |> rgb(240, 255);
    }
    app.{
        reroll_x |> fill_rect(reroll_y, 76, 40, reroll_face),
        reroll_x |> rect(reroll_y, 76, 40, reroll_edge),
    }
    app |> draw_refresh_icon(reroll_x + 21, reroll_y + 20, reroll_ink);
    // Only the remaining count sits next to the icon.
    app |> draw_number_stroked(reroll_x + 42, reroll_y + 11, w.card_rerolls, reroll_ink, 2);
    if reroll_hot && w.card_rerolls > 0 && app.input.clicked && w |> try_reroll(app) {
        ret
    }
    if app.input.clicked {
        w.menu_hot = app.input.mouse_x |> card_at(app.input.mouse_y);
    }
    if w.menu_hot >= 0 {
        let accepted: bool = w |> choose_card(w.menu_hot);
        if accepted {
            app |> audio::card_acquired();
        } else {
            app |> audio::sfx(audio::UI_DENY);
        }
        w.menu_hot = -1;
    }
}

// Speaker toggle drawn just left of a volume row. Returns true on click; the
// caller flips the matching World flag.
fn draw_mute_toggle(app: &mut App, y: i64, muted: bool, color: u32) -> bool {
    let {x: i64 = WIDTH - 290, box: i64 = 24, hot: bool = app.hovered(x, y, box, box)};
    var {face: u32 = 18 |> rgb(26, 52), edge: u32 = 70 |> rgb(96, 150), ink: u32 = color};
    if muted {
        face = 48 |> rgb(18, 28);
        edge = 210 |> rgb(90, 110);
        ink = 255 |> rgb(150, 170);
    }
    if hot {
        edge = 220 |> rgb(245, 255);
    }
    app.{
        x |> fill_rect(y, box, box, face),
        x |> rect(y, box, box, edge),
        1 |> text_size(),
        x + box / 2 |> text_centered(y + 8, "M", ink),
    }
    if muted {
        app.line(x + 5, y + 19, x + 19, y + 5, rgb(255, 120, 140));
    }
    hot && app.input.clicked
}

pub fn draw_pause_menu(app: &mut App, w: &mut World) {
    if !w.paused {
        ret
    }
    // The shop owns input while it is open, so the pause buttons below cannot
    // be clicked through its overlay.
    if w.shop_active {
        ret
    }
    app.overlay(rgb(4, 6, 18), 40);
    // Audio controls mirror the main menu and sit in the same corner.
    w.music_volume = app |> draw_volume_row("MUSIC", w.music_volume, 54, 120 |> rgb(210, 255));
    w.sfx_volume = app |> draw_volume_row("SFX", w.sfx_volume, 82, 255 |> rgb(210, 120));
    if app |> draw_mute_toggle(54, w.music_muted, 120 |> rgb(210, 255)) {
        w.music_muted = !w.music_muted
    }
    if app |> draw_mute_toggle(82, w.sfx_muted, 255 |> rgb(210, 120)) {
        w.sfx_muted = !w.sfx_muted
    }
    app.{
        4 |> text_size(),
        WIDTH / 2 |> text_centered(200, "PAUSED", 120 |> rgb(230, 245)),
        2 |> text_size(),
    }
    // Three equal buttons: CONTINUE, CARDS and EXIT.
    let {
        pause_w: i64 = 170,
        pause_gap: i64 = 16,
        pause_left: i64 = WIDTH / 2 - (pause_w * 3 + pause_gap * 2) / 2,
        continue_x: i64 = pause_left + pause_w / 2,
        cards_x: i64 = continue_x + pause_w + pause_gap,
        exit_btn_x: i64 = cards_x + pause_w + pause_gap,
        pause_y: i64 = HEIGHT / 2 + 40,
        continue_flags: i64 = app |> button_sized(continue_x, pause_y, "CONTINUE", pause_w),
        cards_flags: i64 = app |> button_sized(cards_x, pause_y, "CARDS", pause_w),
        exit_flags: i64 = app |> button_sized(exit_btn_x, pause_y, "EXIT", pause_w),
        go_left: bool = app.just_pressed(ACTION_LEFT) || app.just_pressed(ACTION_FIRE_LEFT),
        go_right: bool = app.just_pressed(ACTION_RIGHT) || app.just_pressed(ACTION_FIRE_RIGHT)
    };
    if go_left && w.pause_focus > 0 {
        w.pause_focus -= 1;
        app |> audio::sfx(audio::UI_MOVE);
    }
    if go_right && w.pause_focus < 2 {
        w.pause_focus += 1;
        app |> audio::sfx(audio::UI_MOVE);
    }
    if w.pause_focus > 2 {
        w.pause_focus = 2
    }
    let focus_cx: i64 = if w.pause_focus == 1 { cards_x } else if w.pause_focus == 2 { exit_btn_x } else { continue_x };
    app.{
        focus_cx - 5 |> line(pause_y - 10, focus_cx, pause_y - 4, 150 |> rgb(240, 255)),
        focus_cx + 5 |> line(pause_y - 10, focus_cx, pause_y - 4, 150 |> rgb(240, 255)),
        focus_cx - 5 |> line(pause_y - 10, focus_cx + 5, pause_y - 10, 150 |> rgb(240, 255)),
        1 |> text_size(),
        WIDTH / 2 |> text_centered(pause_y + 62, "ESC TO RESUME - ARROWS + ENTER", 160 |> rgb(175, 205)),
    }
    let enter: bool = app.just_pressed(ACTION_ACCEPT);
    if continue_flags |> button_clicked() || enter && w.pause_focus == 0 {
        w.paused = false
    }
    // The codex is reachable mid-run; the flag makes the way back resume the
    // same run instead of starting a fresh one.
    if cards_flags |> button_clicked() || enter && w.pause_focus == 1 {
        w.resume_codex = true;
        app.go_to(SCENE_CODEX);
    }
    if exit_flags |> button_clicked() || enter && w.pause_focus == 2 || app.just_pressed(ACTION_MENU) {
        w.paused = false;
        app.go_to(SCENE_MENU);
    }
}

// The counter's wares: gear first, then the three cards rolled for this run.
fn shop_ware_title(w: &World, ware: i64) -> &str {
    match ware {
        0 => "HEART",
        1 => "LIGHT AMMO",
        2 => "HEAVY AMMO",
        _ => w.shop_card[ware - 3] |> card_title(),
    }
}

fn draw_ware_icon(app: &mut App, w: &World, ware: i64, cx: i64, cy: i64) {
    match ware {
        0 => app |> draw_heart(cx - 6, cy - 6, true),
        1 => {
            app.{
                cx - 14 |> fill_rect(cy - 10, 28, 20, 24 |> rgb(46, 72)),
                cx - 14 |> rect(cy - 10, 28, 20, 120 |> rgb(200, 255)),
                cx - 8 |> fill_rect(cy - 4, 5, 12, 150 |> rgb(230, 255)),
                cx - 1 |> fill_rect(cy - 4, 5, 12, 210 |> rgb(245, 255)),
                cx + 6 |> fill_rect(cy - 4, 5, 12, 255 |> rgb(255, 255)),
            }
        },
        2 => {
            app.{
                cx - 14 |> fill_rect(cy - 10, 28, 20, 62 |> rgb(24, 28)),
                cx - 14 |> rect(cy - 10, 28, 20, 255 |> rgb(130, 120)),
                cx - 9 |> fill_rect(cy - 4, 7, 12, 255 |> rgb(110, 90)),
                cx - 1 |> fill_rect(cy - 4, 7, 12, 255 |> rgb(160, 90)),
                cx + 7 |> fill_rect(cy - 4, 7, 12, 255 |> rgb(210, 120)),
            }
        },
        _ => app |> draw_card_icon_small(w.shop_card[ware - 3], cx, cy),
    }
}

fn shop_ware_desc(w: &World, ware: i64) -> &str {
    match ware {
        0 => "Restore one heart container.",
        1 => "Top up the primary magazine.",
        2 => "Add four heavy shells to the reserve.",
        _ => w.shop_card[ware - 3] |> card_desc(),
    }
}

fn draw_ware_cell(app: &mut App, w: &World, ware: i64, x: i64, y: i64) {
    let {
        width: i64 = 280,
        height: i64 = 140,
        sold: bool = w.shop_sold[ware],
        current_price: i64 = ware_price(ware) <| w,
        affordable: bool = w.coins >= current_price,
        hot: bool = !w.shop_ready && (app.hovered(x, y, width, height) || w.shop_focus == ware),
        accent: u32 = if ware >= 3 { rarity_color(card_rarity() <| w.shop_card[ware - 3]) } else { rgb(236, 186) <| 96 }
    };
    var {face: u32 = 14 |> rgb(20, 38), edge: u32 = 66 |> rgb(86, 128)};
    if sold {
        face = 11 |> rgb(14, 24);
        edge = 40 |> rgb(48, 66);
    } else if hot {
        face = accent |> mix(8 |> rgb(12, 22), 0.35);
        edge = accent;
    }
    app.{
        x |> fill_rect(y, width, height, face),
        x |> rect(y, width, height, edge),
        x |> fill_rect(y, width, 3, if sold { edge } else { accent }),
    }
    // Icon sits in a tinted medallion on the left; the text column on the
    // right carries title, category, description and the price pill.
    let {icon_x: i64 = x + 48, icon_y: i64 = y + 54};
    app.fill_circle(icon_x,
        icon_y,
        28,
        if sold { rgb(90, 110) <| 70 } else { accent } |> mix(4 |> rgb(8, 12), 0.55));
    app.circle(icon_x,
        icon_y,
        28,
        if sold { rgb(90, 110) <| 70 } else { accent } |> mix(4 |> rgb(8, 12), 0.25));
    app |> draw_ware_icon(w, ware, icon_x, icon_y);

    let text_x: i64 = x + 88;
    app.{
        1 |> text_size(),
        text_x |> text(y + 16, w |> shop_ware_title(ware), if sold { rgb(150, 165) <| 140 } else { rgb(242, 228) <| 214 }),
    }
    var tag: u32 = 160 |> rgb(165, 190);
    if sold {
        tag = 120 |> rgb(140, 150);
    } else if ware >= 3 {
        tag = accent
    }
    app.text(text_x,
        y + 30,
        if ware >= 3 { card_rarity_name() <| (w.shop_card[ware - 3] |> card_rarity()) } else { "SUPPLY" },
        tag);
    let desc: &str = w |> shop_ware_desc(ware);
    app.text_wrapped_centered(x + 180, y + 48, desc, 172.0, 170 |> rgb(195, 225));

    let {buy_x: i64 = x + width - 82, buy_y: i64 = y + height - 36};
    if sold {
        app.{
            buy_x |> fill_rect(buy_y, 66, 24, 26 |> rgb(30, 42)),
            buy_x |> rect(buy_y, 66, 24, 60 |> rgb(86, 104)),
            buy_x + 33 |> text_centered(buy_y + 8, "SOLD", 140 |> rgb(170, 185)),
        }
    } else {
        let {
            price_color: u32 = if affordable { rgb(255, 232) <| 150 } else { rgb(255, 120, 130) },
            button_face: u32 = if hot && affordable { accent } else if affordable { rgb(44, 74) <| 28 } else { rgb(70, 34) <| 32 },
            button_ink: u32 = if hot && affordable { rgb(18, 22) <| 18 } else if affordable { rgb(242, 250) <| 220 } else { rgb(240, 130, 140) }
        };
        app.{
            x + 74 |> fill_circle(y + height - 18, 6, 255 |> rgb(190, 60)),
            x + 74 |> fill_circle(y + height - 18, 3, 255 |> rgb(244, 170)),
            x + 86 |> number(y + height - 26, current_price, price_color, 2),
            buy_x |> fill_rect(buy_y, 66, 24, button_face),
            buy_x |> rect(buy_y, 66, 24, if affordable { accent } else { rgb(140, 70, 78) }),
            buy_x + 33 |> text_centered(buy_y + 8, "BUY", button_ink),
        }
    }
}

fn shop_try_buy(w: &mut World, app: &mut App, ware: i64) {
    let result: i64 = w |> buy_ware(ware);
    if result == 0 {
        w.shop_notice = 0.0;
        app |> audio::sfx(audio::SHOP_BUY);
    } else {
        w.shop_notice = 1.4;
        app |> audio::sfx(audio::UI_DENY);
    }
}

// The counter inside the shop room: six detailed ware cards in a 3 x 2 grid,
// a sell shelf below with every owned card, and a coin pill in the header.
pub fn draw_shop(app: &mut App, w: &mut World) {
    app.overlay(rgb(8, 10, 24), 232);
    app.{
        2 |> text_size(),
        44 |> text(18, "SHOP", 120 |> rgb(226, 180)),
        1 |> text_size(),
        44 |> text(46, w.shop_talk |> shop_line(), 200 |> rgb(196, 220)),
    }
    // Coin pill, pinned to the top-right corner.
    let {pill_x: i64 = WIDTH - 162, pill_y: i64 = 16, pill_w: i64 = 118, pill_h: i64 = 30};
    app.{
        pill_x |> fill_rect(pill_y, pill_w, pill_h, 24 |> rgb(20, 34)),
        pill_x |> rect(pill_y, pill_w, pill_h, 76 |> rgb(150, 112)),
        pill_x + 18 |> fill_circle(pill_y + 15, 7, 255 |> rgb(190, 60)),
        pill_x + 18 |> fill_circle(pill_y + 15, 3, 255 |> rgb(244, 170)),
    }
    let coin_color: u32 = 255 |> rgb(228, 160);
    app.number(pill_x + pill_w - 12 - (w.coins |> number_width(2)),
        pill_y + 8,
        w.coins,
        coin_color,
        2);

    if w.shop_notice > 0.0 {
        w.shop_notice -= app.dt;
        app.text_centered(WIDTH / 2, 66, "CANNOT BUY THAT", rgb(255, 110, 120));
    }

    var ware: i64 = 0;
    while ware < SHOP_WARES {
        let {
            column: i64 = ware % 3,
            row: i64 = ware / 3,
            x: i64 = 44 + column * 292,
            y: i64 = 86 + row * 150
        };
        app |> draw_ware_cell(w, ware, x, y);
        if !w.shop_ready && app.input.clicked && app.hovered(x, y, 280, 140) {
            w |> shop_try_buy(app, ware);
        }
        ware += 1;
    }

    // Sell shelf: every owned card shown with its title and resale value.
    let {shelf_x: i64 = 44, shelf_y: i64 = 388, shelf_w: i64 = 872, shelf_h: i64 = 170};
    app.{
        shelf_x |> fill_rect(shelf_y, shelf_w, shelf_h, 16 |> rgb(14, 24)),
        shelf_x |> rect(shelf_y, shelf_w, shelf_h, 92 |> rgb(72, 60)),
        shelf_x |> fill_rect(shelf_y, shelf_w, 2, 74 |> rgb(170, 130)),
        1 |> text_size(),
        shelf_x + 16 |> text(shelf_y + 12, "SELL CARDS", 140 |> rgb(224, 196)),
        shelf_x + shelf_w - 16 - 126 |> text(shelf_y + 12, "CLICK TO SELL", 196 |> rgb(140, 165)),
    }
    if w.owned_count <= 0 {
        app.text_centered(WIDTH / 2, shelf_y + 80, "NO CARDS TO SELL YET", 190 |> rgb(130, 155));
    }
    var sell_slot: i64 = 0;
    while sell_slot < w.owned_count && sell_slot < 12 {
        let {
            card: i64 = w.owned_cards[sell_slot],
            sell_column: i64 = sell_slot % 6,
            sell_row: i64 = sell_slot / 6,
            sx: i64 = shelf_x + 26 + sell_column * 138,
            sy: i64 = shelf_y + 36 + sell_row * 60,
            sell_hot: bool = app.hovered(sx, sy, 130, 52)
        };
        var {sell_face: u32 = 12 |> rgb(18, 32), sell_edge: u32 = 48 |> rgb(62, 92)};
        if sell_hot {
            sell_face = 28 |> rgb(42, 70);
            sell_edge = 220 |> rgb(230, 150);
        }
        app.{
            sx |> fill_rect(sy, 130, 52, sell_face),
            sx |> rect(sy, 130, 52, sell_edge),
            sx |> fill_rect(sy, 3, 52, rarity_color(card |> card_rarity())),
        }
        app |> draw_card_icon_small(card, sx + 22, sy + 26);
        app.{
            1 |> text_size(),
            sx + 44 |> text(sy + 10, card |> card_title(), if sell_hot { rgb(235, 245) <| 255 } else { rgb(210, 228) <| 215 }),
            sx + 44 |> fill_circle(sy + 35, 4, 255 |> rgb(190, 60)),
            sx + 52 |> number(sy + 29, card |> card_sell_price(), 255 |> rgb(244, 180), 1),
        }
        if !w.shop_ready && sell_hot && app.input.clicked {
            let sold_ok: bool = w |> sell_card(sell_slot) == 0;
            if sold_ok {
                app |> audio::sfx(audio::COIN);
            }
        }
        sell_slot += 1;
    }

    let {
        go_left: bool = app.just_pressed(ACTION_LEFT) || app.just_pressed(ACTION_FIRE_LEFT),
        go_right: bool = app.just_pressed(ACTION_RIGHT) || app.just_pressed(ACTION_FIRE_RIGHT),
        go_up: bool = app.just_pressed(ACTION_UP) || app.just_pressed(ACTION_FIRE_UP),
        go_down: bool = app.just_pressed(ACTION_DOWN) || app.just_pressed(ACTION_FIRE_DOWN)
    };
    if go_left && w.shop_focus > 0 {
        w.shop_focus -= 1;
        app |> audio::sfx(audio::UI_MOVE);
    }
    if go_right && w.shop_focus < SHOP_WARES - 1 {
        w.shop_focus += 1;
        app |> audio::sfx(audio::UI_MOVE);
    }
    if go_up && w.shop_focus >= 3 {
        w.shop_focus -= 3;
        app |> audio::sfx(audio::UI_MOVE);
    }
    if go_down && w.shop_focus < 3 {
        w.shop_focus += 3;
        app |> audio::sfx(audio::UI_MOVE);
    }
    if !w.shop_ready && app.just_pressed(ACTION_ACCEPT) {
        w |> shop_try_buy(app, w.shop_focus);
    }

    app.{
        1 |> text_size(),
        WIDTH / 2 |> text_centered(HEIGHT - 74, "ARROWS SELECT - ENTER BUY - ESC BACK", 150 |> rgb(150, 180)),
    }
    let back_flags: i64 = app |> button_sized(WIDTH / 2, HEIGHT - 56, "BACK", 140);
    if !w.shop_ready && (back_flags |> button_clicked() || app.just_pressed(ACTION_MENU) || app.just_pressed(ACTION_QUIT) || app.just_pressed(ACTION_USE)) {
        w.shop_active = false;
        app |> audio::sfx(audio::UI_BACK);
        ret;
    }
    w.shop_ready = false;
}

pub fn draw_menu(app: &mut App, w: &mut World) {
    app.gradient(rgb(8, 10, 30), rgb(22, 12, 46));
    app |> draw_stars(&w.star_x, &w.star_y, &w.star_phase);

    var title_bob: i64 = (sin(app.time * 1.4) * 6.0) as i64;
    app.{
        5 |> text_size(),
        WIDTH / 2 |> text_centered(92 + title_bob + 3, "ORB DRIFT", 22 |> rgb(40, 90)),
        WIDTH / 2 |> text_centered(92 + title_bob, "ORB DRIFT", 96 |> rgb(240, 250)),
        1 |> text_size(),
        WIDTH / 2 |> text_centered(160, "A PROTEA 2D ENGINE DEMO", 150 |> rgb(170, 220)),
        WIDTH / 2 - 180 |> line(180, WIDTH / 2 + 110, 180, 60 |> rgb(110, 180)),
    }

    app.text_size(2);
    // One fixed size for the whole menu: the four entries are a single stack.
    let {
        menu_w: i64 = 260,
        start_y: i64 = 244,
        start_flags: i64 = app |> button_sized(WIDTH / 2, start_y, "START", menu_w)
    };

    app.text_size(1);
    // Pinned to the bottom-left corner, with the label vertically centered
    // against the cap buttons.
    let {fps_y: i64 = HEIGHT - 40, fps_w: i64 = 52, fps_h: i64 = 24};
    var fps_x: i64 = 52;
    app.text(fps_x - 32, fps_y + (fps_h - 7) / 2, "FPS", rgb(140, 160, 200));
    var fps_slot: i64 = 0;
    while fps_slot < 3 {
        let box_x: i64 = fps_x + fps_slot * (fps_w + 6);
        let cap: i64 = match fps_slot {
            1 => 60,
            2 => 0,
            _ => 30,
        };
        let {
            selected: bool = app.fps_cap == cap,
            hot: bool = app.hovered(box_x, fps_y, fps_w, fps_h)
        };
        var {
            face: u32 = 14 |> rgb(20, 40),
            edge: u32 = 46 |> rgb(60, 96),
            label: u32 = 150 |> rgb(170, 210)
        };
        if selected {
            face = 28 |> rgb(88, 130);
            edge = 120 |> rgb(230, 250);
            label = 240 |> rgb(252, 255);
        }
        if hot {
            edge = 200 |> rgb(245, 255);
        }
        app.{
            box_x |> fill_rect(fps_y, fps_w, fps_h, face),
            box_x |> rect(fps_y, fps_w, fps_h, edge),
            2 |> text_size(),
        }
        let cap_label: &str = match cap {
            0 => "MAX",
            60 => "60",
            _ => "30",
        };
        app.{
            box_x + fps_w / 2 |> text_centered(fps_y + 5, cap_label, label),
            1 |> text_size(),
        }
        if hot && app.input.clicked {
            app.set_fps_cap(cap);
            app |> audio::sfx(audio::UI_FPS_CAP);
        }
        fps_slot += 1;
    }

    app.text_size(1);
    w.music_volume = app |> draw_volume_row("MUSIC", w.music_volume, 24, 120 |> rgb(210, 255));
    w.sfx_volume = app |> draw_volume_row("SFX", w.sfx_volume, 52, 255 |> rgb(210, 120));
    if app |> draw_mute_toggle(24, w.music_muted, 120 |> rgb(210, 255)) {
        w.music_muted = !w.music_muted
    }
    if app |> draw_mute_toggle(52, w.sfx_muted, 255 |> rgb(210, 120)) {
        w.sfx_muted = !w.sfx_muted
    }

    // The menu is one vertical list: START, CARDS, MUSIC and QUIT share the
    // same centre and a proportional gap. Up/Down (W/S or the arrow keys) move
    // the focus, Enter activates it, and the mouse still works directly on any
    // button.
    app.text_size(2);
    let {
        cards_y: i64 = 300,
        music_y: i64 = 356,
        quit_y: i64 = 412,
        cards_flags: i64 = app |> button_sized(WIDTH / 2, cards_y, "CARDS", menu_w),
        music_flags: i64 = app |> button_sized(WIDTH / 2, music_y, "MUSIC", menu_w),
        quit_flags: i64 = app |> button_sized(WIDTH / 2, quit_y, "QUIT", menu_w)
    };

    let {
        menu_up: bool = app.just_pressed(ACTION_UP) || app.just_pressed(ACTION_FIRE_UP),
        menu_down: bool = app.just_pressed(ACTION_DOWN) || app.just_pressed(ACTION_FIRE_DOWN)
    };
    if menu_up && w.menu_focus > 0 {
        w.menu_focus -= 1;
        app |> audio::sfx(audio::UI_MOVE);
    }
    if menu_down && w.menu_focus < 3 {
        w.menu_focus += 1;
        app |> audio::sfx(audio::UI_MOVE);
    }
    let hot_now: i64 = if button_hovered(start_flags) { 0 } else if button_hovered(cards_flags) { 1 } else if button_hovered(music_flags) { 2 } else if button_hovered(quit_flags) { 3 } else { -1 };
    if hot_now != w.menu_hot && hot_now >= 0 {
        w.menu_focus = hot_now;
        app |> audio::sfx(audio::UI_HOVER);
    }
    w.menu_hot = hot_now;
    w.menu_focus = if w.menu_focus < 0 { 0 } else if w.menu_focus > 3 { 3 } else { w.menu_focus };

    // A thin outer frame marks the keyboard focus without changing the
    // button's own mouse highlight. Every entry has the same footprint.
    let focus_y: i64 = match w.menu_focus {
        1 => cards_y,
        2 => music_y,
        3 => quit_y,
        _ => start_y,
    };
    app.rect(WIDTH / 2 - menu_w / 2 - 4, focus_y - 4, menu_w + 8, 48, rgb(150, 240, 255));

    let {
        best_value: i64 = w.best as i64,
        best_y: i64 = HEIGHT - 22,
        best_x: i64 = WIDTH - 14 - (number_width(1) <| best_value) - 10 - ("BEST TIME" |> text_width(1))
    };
    app.{
        1 |> text_size(),
        WIDTH / 2 |> text_centered(HEIGHT - 150, "WASD MOVE - MOUSE AIM - LMB SHOOT - V AKIMBO", 130 |> rgb(150, 190)),
        WIDTH / 2 |> text_centered(HEIGHT - 132, "RMB SONAR - E CHEST - 1 2 3 WEAPON", 130 |> rgb(150, 190)),
        WIDTH / 2 |> text_centered(HEIGHT - 116, "CLEAR ROOMS - OPEN DOORS - FIND THE BOSS", 110 |> rgb(130, 175)),
        WIDTH / 2 |> text_centered(HEIGHT - 100, "AMMO DROPS FROM ENEMIES", 100 |> rgb(120, 160)),
        best_x |> text(best_y, "BEST TIME", 150 |> rgb(150, 170)),
        WIDTH - 14 - (best_value |> number_width(1)) |> number(best_y, best_value, 255 |> rgb(220, 120), 1),
    }

    let activate: i64 = if button_clicked(start_flags) { 0 } else if button_clicked(cards_flags) { 1 } else if button_clicked(music_flags) { 2 } else if button_clicked(quit_flags) { 3 } else if app.just_pressed(ACTION_ACCEPT) { w.menu_focus } else { -1 };
    match activate {
        0 => {
            app |> audio::sfx(audio::UI_MENU_START);
            app.go_to(SCENE_PLAY);
        },
        1 => {
            app |> audio::sfx(audio::UI_MENU_CODEX);
            app.go_to(SCENE_CODEX);
        },
        2 => {
            w.editor_playing = false;
            app.go_to(SCENE_MUSIC);
        },
        3 => {
            app.running = false;
        },
        _ => {},
    }
}

// Draw the victory summary with the run time and the retry/menu buttons.
pub fn draw_victory(app: &mut App, w: &mut World) {
    app.gradient(rgb(10, 20, 18), rgb(8, 30, 26));
    app |> draw_stars(&w.star_x, &w.star_y, &w.star_phase);

    app.{
        4 |> text_size(),
        WIDTH / 2 |> text_centered(110, "VICTORY", 120 |> rgb(240, 180)),
        1 |> text_size(),
        WIDTH / 2 |> text_centered(170, "TIME", 160 |> rgb(170, 200)),
        3 |> text_size(),
        WIDTH / 2 |> text_centered(188, "00000", 20 |> rgb(20, 30)),
    }
    let time_width: i64 = (w.survived as i64) |> number_width(3);
    app.{
        WIDTH / 2 - time_width / 2 |> number(188, w.survived as i64, 255 |> rgb(255, 255), 3),
        1 |> text_size(),
        WIDTH / 2 |> text_centered(228, "BEST TIME", 160 |> rgb(170, 200)),
        2 |> text_size(),
    }
    let best_width: i64 = (w.best as i64) |> number_width(2);
    app.number(WIDTH / 2 - best_width / 2, 246, w.best as i64, rgb(255, 215, 120), 2);

    app.text_size(2);
    let {
        retry_x: i64 = WIDTH / 2 - 90,
        menu_x: i64 = WIDTH / 2 + 90,
        button_w: i64 = 150,
        button_y: i64 = 320,
        button_h: i64 = 40,
        retry_flags: i64 = app |> button_sized(retry_x, button_y, "RETRY", button_w),
        menu_flags: i64 = app |> button_sized(menu_x, button_y, "MENU", button_w)
    };

    let over_hot: i64 = if button_hovered(retry_flags) { 0 } else if button_hovered(menu_flags) { 1 } else { -1 };
    if over_hot != w.menu_hot && over_hot >= 0 {
        w.menu_focus = over_hot;
        app |> audio::sfx(audio::UI_MENU_OVER);
    }
    w.menu_hot = over_hot;
    w.menu_focus = if w.menu_focus < 0 { 0 } else if w.menu_focus > 1 { 1 } else { w.menu_focus };

    let {
        over_left: bool = app.just_pressed(ACTION_LEFT) || app.just_pressed(ACTION_FIRE_LEFT),
        over_right: bool = app.just_pressed(ACTION_RIGHT) || app.just_pressed(ACTION_FIRE_RIGHT)
    };
    if over_left && w.menu_focus > 0 {
        w.menu_focus -= 1;
        app |> audio::sfx(audio::UI_MOVE);
    }
    if over_right && w.menu_focus < 1 {
        w.menu_focus += 1;
        app |> audio::sfx(audio::UI_MOVE);
    }
    let focus_cx: i64 = if w.menu_focus == 0 { retry_x } else { menu_x };
    app.rect(focus_cx - button_w / 2 - 4,
        button_y - 4,
        button_w + 8,
        button_h + 8,
        rgb(150, 240, 255));

    app.{
        1 |> text_size(),
        WIDTH / 2 |> text_centered(HEIGHT - 140, "A/D OR ARROWS - ENTER - R RETRY - M MENU - ESC QUIT", 140 |> rgb(150, 180)),
    }

    let activate: i64 = if button_clicked(retry_flags) { 0 } else if button_clicked(menu_flags) { 1 } else if app.just_pressed(ACTION_ACCEPT) { w.menu_focus } else { -1 };
    if activate == 0 || app.just_pressed(ACTION_RETRY) {
        app.go_to(SCENE_PLAY);
    }
    if activate == 1 || app.just_pressed(ACTION_MENU) {
        app.go_to(SCENE_MENU);
    }
    if app.just_pressed(ACTION_CANCEL) {
        app.go_to(SCENE_MENU);
    }
}
