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
        if card_category(card) == category {
            count += 1
        }
        card += 1;
    }
    let rows: i64 = (count + 1) / 2;
    CODEX_PANEL_HEADER + rows * CODEX_CELL_HEIGHT + CODEX_PANEL_PAD
}

fn codex_category_color(category: i64) -> u32 {
    ret match category {
        0 => rgb(255, 150, 96),
        1 => rgb(255, 214, 110),
        2 => rgb(126, 236, 168),
        _ => rgb(150, 190, 255),
    };
}

// One sticker: icon on the left, name and rarity on the right. The rarity tint
// on the frame keeps the tier readable without a separate text column.
fn draw_codex_card(app: &mut App, card: i64, x: i64, y: i64) {
    let {rarity: i64 = card_rarity(card), accent: u32 = rarity_color(rarity)};
    app.{
        fill_rect(x, y + 2, 154, 40, rgb(9, 12, 26)),
        rect(x, y + 2, 154, 40, mix(accent, rgb(10, 12, 26), 0.55)),
        fill_rect(x, y + 2, 3, 40, accent),
    }
    draw_card_icon_small(app, card, x + 24, y + 22);
    app.{
        text_size(1),
        text(x + 48, y + 7, card_title(card), rgb(228, 238, 252)),
        text(x + 48, y + 19, card_rarity_name(rarity), accent),
        text(x + 48, y + 30, card_type_name(card), rgb(120, 140, 175)),
    }
}

fn draw_codex_panel(app: &mut App, title: &str, category: i64, x: i64, y: i64) {
    let {accent: u32 = codex_category_color(category), height: i64 = codex_panel_height(category)};
    app.{
        fill_rect(x, y, CODEX_PANEL_WIDTH, height, rgb(12, 16, 34)),
        rect(x, y, CODEX_PANEL_WIDTH, height, mix(accent, rgb(10, 12, 26), 0.4)),
        fill_rect(x, y, CODEX_PANEL_WIDTH, 2, accent),
        text_size(2),
        text(x + 12, y + 10, title, accent),
        text_size(1),
        line(x + 12, y + 32, x + CODEX_PANEL_WIDTH - 12, y + 32, mix(accent, rgb(10, 12, 26), 0.6)),
    }
    var {slot: i64 = 0, card: i64 = 0};
    while card < CARD_COUNT {
        if card_category(card) == category {
            let {column: i64 = slot % 2, row: i64 = slot / 2};
            draw_codex_card(app,
                card,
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
        weapons_h: i64 = codex_panel_height(0),
        mods_h: i64 = codex_panel_height(1),
        survival_h: i64 = codex_panel_height(2),
        utility_h: i64 = codex_panel_height(3),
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
    draw_codex_panel(app, "WEAPONS", 0, left, top - scroll_offset);
    draw_codex_panel(app, "GUN MODS + AMMO", 1, right, top - scroll_offset);
    draw_codex_panel(app, "SURVIVAL", 2, left, survival_y - scroll_offset);
    draw_codex_panel(app, "UTILITY", 3, right, utility_y - scroll_offset);
    // Cover the scrolled-away strips above and below the album viewport, then
    // redraw the title and the bottom control row above them.
    if max_scroll > 0.0 {
        app.{
            fill_rect(0, 0, WIDTH, top, rgb(10, 30, 58)),
            fill_rect(0, view_bottom, WIDTH, HEIGHT - view_bottom, rgb(12, 46, 72)),
        }
    }
    app.{
        text_size(3),
        text_centered(WIDTH / 2, 48, "CARD ALBUM", rgb(255, 230, 160)),
    }
    if max_scroll > 0.0 {
        let {
            scroll_track_height: i64 = view_height - thumb_height,
            thumb_y: i64 = top + ((scroll_track_height as f64) * (w.codex_scroll / max_scroll)) as i64
        };
        var thumb_color: u32 = rgb(100, 190, 230);
        if w.codex_drag || bar_hover {
            thumb_color = rgb(170, 240, 255)
        }
        app.{
            fill_rect(bar_x, top, bar_width, view_height, rgb(18, 22, 38)),
            rect(bar_x, top, bar_width, view_height, rgb(50, 76, 112)),
            fill_rect(bar_x + 2, thumb_y, bar_width - 4, thumb_height, thumb_color),
        }
    }
    app.text_size(2);
    let back_flags: i64 = button_sized(app, WIDTH / 2, HEIGHT - 56, "BACK", 160);
    if button_clicked(back_flags) || app.just_pressed(ACTION_ACCEPT) || app.just_pressed(ACTION_CANCEL) || app.just_pressed(ACTION_QUIT) {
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
    roll_offer(w);
    audio::sfx(app, audio::UI_CARD_REROLL);
    w.menu_hot = -1;
    true
}

pub fn draw_card_choices(app: &mut App, w: &mut World) {
    app.overlay(rgb(4, 6, 20), 165);
    if w.card_level_up {
        // A slow fan of light rays behind the offer marks the level-up moment.
        let {
            level_pulse: f64 = sin(app.time * 5.0) * 0.5 + 0.5,
            ray_color: u32 = mix(rgb(24, 70, 46), rgb(120, 240, 170), 0.35 + level_pulse * 0.35)
        };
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
            circle(WIDTH / 2, 286, 148 + (level_pulse * 10.0) as i64, rgb(72, 170, 116)),
            circle(WIDTH / 2, 286, 214 + (level_pulse * 14.0) as i64, rgb(40, 96, 68)),
        }
    }
    app.text_size(2);
    let title_pulse: i64 = (sin(app.time * 7.0) * 8.0) as i64;
    app.{
        text_centered(WIDTH / 2, 112, "LEVEL UP!", rgb(42, 90, 62)),
        text_centered(WIDTH / 2, 110, "LEVEL UP!", rgb(170 + title_pulse, 255, 200)),
        text_size(1),
    }
    if w.card_notice > 0.0 {
        w.card_notice -= app.dt;
        app.text_centered(WIDTH / 2, HEIGHT - 86, "CANNOT AFFORD THAT CARD", rgb(255, 110, 120));
    }
    var row: i64 = 0;
    while row < 3 {
        let {
            x: i64 = card_x_for(row),
            cx: i64 = x + CARD_WIDTH / 2,
            hot: bool = app.hovered(x, CARD_TOP, CARD_WIDTH, CARD_HEIGHT) || w.card_focus == row
        };
        // One read of the offered card; every label and icon below reuses it.
        let {
            card_id: i64 = w.card_choice[row],
            rarity: i64 = card_rarity(card_id),
            accent: u32 = rarity_color(rarity),
            affordable: bool = card_affordable(w, card_id)
        };
        var {
            face: u32 = rgb(14, 20, 40),
            edge: u32 = mix(accent, rgb(10, 12, 26), 0.45),
            number_color: u32 = accent
        };
        if hot {
            face = rgb(24, 40, 74);
            edge = accent;
            number_color = rgb(255, 255, 255);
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
            rect(x, CARD_TOP, CARD_WIDTH, CARD_HEIGHT, edge),
            number(cx - (row + number_width(1, 3) / 2), 164, row + 1, number_color, 3),
            text_size(1),
            text_centered(cx, 198, card_rarity_name(rarity), accent),
            line(x + 26, 210, x + CARD_WIDTH - 26, 210, edge),
            text_size(2),
            text_centered(cx, 220, card_title(card_id), rgb(255, 240, 200)),
        }
        draw_card_icon(app, card_id, cx, 266);
        app.text_size(1);
        app.text_wrapped_centered(cx,
            304,
            card_desc(card_id),
            (CARD_WIDTH - 40) as f64,
            rgb(190, 205, 230));
        app.text_centered(cx, 412, card_type_name(card_id), mix(accent, rgb(140, 150, 180), 0.45));
        if card_cost_kind(card_id) > 0 {
            let cost_label: &str = card_cost_text(card_id);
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
    if app.just_pressed(ACTION_RETRY) && try_reroll(w, app) {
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
            start_run(w, app);
            audio::sfx(app, audio::CARD_RESET);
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
        audio::sfx(app, audio::UI_MOVE);
    }
    if go_right && w.card_focus < 2 {
        w.card_focus += 1;
        audio::sfx(app, audio::UI_MOVE);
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
        reroll_face: u32 = rgb(18, 26, 52),
        reroll_edge: u32 = rgb(70, 96, 150),
        reroll_ink: u32 = rgb(236, 248, 255)
    };
    if w.card_rerolls <= 0 {
        reroll_face = rgb(14, 18, 32);
        reroll_edge = rgb(46, 56, 82);
        reroll_ink = rgb(90, 104, 132);
    } else if reroll_hot {
        reroll_face = rgb(32, 64, 110);
        reroll_edge = rgb(150, 240, 255);
    }
    app.{
        fill_rect(reroll_x, reroll_y, 76, 40, reroll_face),
        rect(reroll_x, reroll_y, 76, 40, reroll_edge),
    }
    draw_refresh_icon(app, reroll_x + 21, reroll_y + 20, reroll_ink);
    // Only the remaining count sits next to the icon.
    draw_number_stroked(app, reroll_x + 42, reroll_y + 11, w.card_rerolls, reroll_ink, 2);
    if reroll_hot && w.card_rerolls > 0 && app.input.clicked && try_reroll(w, app) {
        ret
    }
    if app.input.clicked {
        w.menu_hot = card_at(app.input.mouse_x, app.input.mouse_y)
    }
    if w.menu_hot >= 0 {
        let accepted: bool = choose_card(w, w.menu_hot);
        if accepted {
            audio::card_acquired(app);
        } else {
            audio::sfx(app, audio::UI_DENY);
        }
        w.menu_hot = -1;
    }
}

// Speaker toggle drawn just left of a volume row. Returns true on click; the
// caller flips the matching World flag.
fn draw_mute_toggle(app: &mut App, y: i64, muted: bool, color: u32) -> bool {
    let {x: i64 = WIDTH - 290, box: i64 = 24, hot: bool = app.hovered(x, y, box, box)};
    var {face: u32 = rgb(18, 26, 52), edge: u32 = rgb(70, 96, 150), ink: u32 = color};
    if muted {
        face = rgb(48, 18, 28);
        edge = rgb(210, 90, 110);
        ink = rgb(255, 150, 170);
    }
    if hot {
        edge = rgb(220, 245, 255)
    }
    app.{
        fill_rect(x, y, box, box, face),
        rect(x, y, box, box, edge),
        text_size(1),
        text_centered(x + box / 2, y + 8, "M", ink),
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
    w.music_volume = draw_volume_row(app, "MUSIC", w.music_volume, 54, rgb(120, 210, 255));
    w.sfx_volume = draw_volume_row(app, "SFX", w.sfx_volume, 82, rgb(255, 210, 120));
    if draw_mute_toggle(app, 54, w.music_muted, rgb(120, 210, 255)) {
        w.music_muted = !w.music_muted
    }
    if draw_mute_toggle(app, 82, w.sfx_muted, rgb(255, 210, 120)) {
        w.sfx_muted = !w.sfx_muted
    }
    app.{
        text_size(4),
        text_centered(WIDTH / 2, 200, "PAUSED", rgb(120, 230, 245)),
        text_size(2),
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
        continue_flags: i64 = button_sized(app, continue_x, pause_y, "CONTINUE", pause_w),
        cards_flags: i64 = button_sized(app, cards_x, pause_y, "CARDS", pause_w),
        exit_flags: i64 = button_sized(app, exit_btn_x, pause_y, "EXIT", pause_w),
        go_left: bool = app.just_pressed(ACTION_LEFT) || app.just_pressed(ACTION_FIRE_LEFT),
        go_right: bool = app.just_pressed(ACTION_RIGHT) || app.just_pressed(ACTION_FIRE_RIGHT)
    };
    if go_left && w.pause_focus > 0 {
        w.pause_focus -= 1;
        audio::sfx(app, audio::UI_MOVE);
    }
    if go_right && w.pause_focus < 2 {
        w.pause_focus += 1;
        audio::sfx(app, audio::UI_MOVE);
    }
    if w.pause_focus > 2 {
        w.pause_focus = 2
    }
    let focus_cx: i64 = if w.pause_focus == 1 { cards_x } else if w.pause_focus == 2 { exit_btn_x } else { continue_x };
    app.{
        line(focus_cx - 5, pause_y - 10, focus_cx, pause_y - 4, rgb(150, 240, 255)),
        line(focus_cx + 5, pause_y - 10, focus_cx, pause_y - 4, rgb(150, 240, 255)),
        line(focus_cx - 5, pause_y - 10, focus_cx + 5, pause_y - 10, rgb(150, 240, 255)),
        text_size(1),
        text_centered(WIDTH / 2, pause_y + 62, "ESC TO RESUME - ARROWS + ENTER", rgb(160, 175, 205)),
    }
    let enter: bool = app.just_pressed(ACTION_ACCEPT);
    if button_clicked(continue_flags) || enter && w.pause_focus == 0 {
        w.paused = false
    }
    // The codex is reachable mid-run; the flag makes the way back resume the
    // same run instead of starting a fresh one.
    if button_clicked(cards_flags) || enter && w.pause_focus == 1 {
        w.resume_codex = true;
        app.go_to(SCENE_CODEX);
    }
    if button_clicked(exit_flags) || enter && w.pause_focus == 2 || app.just_pressed(ACTION_MENU) {
        w.paused = false;
        app.go_to(SCENE_MENU);
    }
}

// The counter's wares: gear first, then the three cards rolled for this run.
fn shop_ware_title(w: &World, ware: i64) -> &str {
    match ware {
        0 => "HEART",
        1 => "MEDIUM AMMO",
        2 => "HEAVY AMMO",
        _ => card_title(w.shop_card[ware - 3]),
    }
}

fn draw_ware_icon(app: &mut App, w: &World, ware: i64, cx: i64, cy: i64) {
    match ware {
        0 => draw_heart(app, cx - 6, cy - 6, true),
        1 => {
            app.{
                fill_rect(cx - 14, cy - 10, 28, 20, rgb(62, 46, 18)),
                rect(cx - 14, cy - 10, 28, 20, rgb(255, 214, 110)),
                fill_rect(cx - 8, cy - 4, 5, 12, rgb(255, 210, 90)),
                fill_rect(cx - 1, cy - 4, 5, 12, rgb(255, 240, 160)),
                fill_rect(cx + 6, cy - 4, 5, 12, rgb(255, 255, 220)),
            }
        },
        2 => {
            app.{
                fill_rect(cx - 14, cy - 10, 28, 20, rgb(62, 24, 28)),
                rect(cx - 14, cy - 10, 28, 20, rgb(255, 130, 120)),
                fill_rect(cx - 9, cy - 4, 7, 12, rgb(255, 110, 90)),
                fill_rect(cx - 1, cy - 4, 7, 12, rgb(255, 160, 90)),
                fill_rect(cx + 7, cy - 4, 7, 12, rgb(255, 210, 120)),
            }
        },
        _ => draw_card_icon_small(app, w.shop_card[ware - 3], cx, cy),
    }
}

fn shop_ware_desc(w: &World, ware: i64) -> &str {
    match ware {
        0 => "Restore one heart container.",
        1 => "Add four medium rounds to the reserve.",
        2 => "Add four heavy shells to the reserve.",
        _ => card_desc(w.shop_card[ware - 3]),
    }
}

fn draw_ware_cell(app: &mut App, w: &World, ware: i64, x: i64, y: i64) {
    let {
        width: i64 = 280,
        height: i64 = 140,
        sold: bool = w.shop_sold[ware],
        current_price: i64 = ware_price(w, ware),
        affordable: bool = w.coins >= current_price,
        hot: bool = !w.shop_ready && (app.hovered(x, y, width, height) || w.shop_focus == ware),
        accent: u32 = if ware >= 3 { rarity_color(card_rarity(w.shop_card[ware - 3])) } else { rgb(96, 236, 186) }
    };
    var {face: u32 = rgb(14, 20, 38), edge: u32 = rgb(66, 86, 128)};
    if sold {
        face = rgb(11, 14, 24);
        edge = rgb(40, 48, 66);
    } else if hot {
        face = mix(accent, rgb(8, 12, 22), 0.35);
        edge = accent;
    }
    app.{
        fill_rect(x, y, width, height, face),
        rect(x, y, width, height, edge),
        fill_rect(x, y, width, 3, if sold { edge } else { accent }),
    }
    // Icon sits in a tinted medallion on the left; the text column on the
    // right carries title, category, description and the price pill.
    let {icon_x: i64 = x + 48, icon_y: i64 = y + 54};
    app.fill_circle(icon_x,
        icon_y,
        28,
        mix(if sold { rgb(70, 90, 110) } else { accent }, rgb(4, 8, 12), 0.55));
    app.circle(icon_x,
        icon_y,
        28,
        mix(if sold { rgb(70, 90, 110) } else { accent }, rgb(4, 8, 12), 0.25));
    draw_ware_icon(app, w, ware, icon_x, icon_y);

    let text_x: i64 = x + 88;
    app.{
        text_size(1),
        text(text_x, y + 16, shop_ware_title(w, ware), if sold { rgb(140, 150, 165) } else { rgb(214, 242, 228) }),
    }
    var tag: u32 = rgb(160, 165, 190);
    if sold {
        tag = rgb(120, 140, 150)
    } else if ware >= 3 {
        tag = accent
    }
    app.text(text_x,
        y + 30,
        if ware >= 3 { card_rarity_name(card_rarity(w.shop_card[ware - 3])) } else { "SUPPLY" },
        tag);
    let desc: &str = shop_ware_desc(w, ware);
    app.text_wrapped_centered(x + 180, y + 48, desc, 172.0, rgb(170, 195, 225));

    let {buy_x: i64 = x + width - 82, buy_y: i64 = y + height - 36};
    if sold {
        app.{
            fill_rect(buy_x, buy_y, 66, 24, rgb(26, 30, 42)),
            rect(buy_x, buy_y, 66, 24, rgb(60, 86, 104)),
            text_centered(buy_x + 33, buy_y + 8, "SOLD", rgb(140, 170, 185)),
        }
    } else {
        let {
            price_color: u32 = if affordable { rgb(150, 255, 232) } else { rgb(255, 120, 130) },
            button_face: u32 = if hot && affordable { accent } else if affordable { rgb(28, 44, 74) } else { rgb(32, 70, 34) },
            button_ink: u32 = if hot && affordable { rgb(18, 18, 22) } else if affordable { rgb(220, 242, 250) } else { rgb(240, 130, 140) }
        };
        app.{
            fill_circle(x + 74, y + height - 18, 6, rgb(255, 190, 60)),
            fill_circle(x + 74, y + height - 18, 3, rgb(255, 244, 170)),
            number(x + 86, y + height - 26, current_price, price_color, 2),
            fill_rect(buy_x, buy_y, 66, 24, button_face),
            rect(buy_x, buy_y, 66, 24, if affordable { accent } else { rgb(140, 70, 78) }),
            text_centered(buy_x + 33, buy_y + 8, "BUY", button_ink),
        }
    }
}

fn shop_try_buy(w: &mut World, app: &mut App, ware: i64) {
    let result: i64 = buy_ware(w, ware);
    if result == 0 {
        w.shop_notice = 0.0;
        audio::sfx(app, audio::SHOP_BUY);
    } else {
        w.shop_notice = 1.4;
        audio::sfx(app, audio::UI_DENY);
    }
}

// The counter inside the shop room: six detailed ware cards in a 3 x 2 grid,
// a sell shelf below with every owned card, and a coin pill in the header.
pub fn draw_shop(app: &mut App, w: &mut World) {
    app.overlay(rgb(8, 10, 24), 232);
    app.{
        text_size(2),
        text(44, 18, "SHOP", rgb(120, 226, 180)),
        text_size(1),
        text(44, 46, shop_line(w.shop_talk), rgb(200, 196, 220)),
    }
    // Coin pill, pinned to the top-right corner.
    let {pill_x: i64 = WIDTH - 162, pill_y: i64 = 16, pill_w: i64 = 118, pill_h: i64 = 30};
    app.{
        fill_rect(pill_x, pill_y, pill_w, pill_h, rgb(24, 20, 34)),
        rect(pill_x, pill_y, pill_w, pill_h, rgb(76, 150, 112)),
        fill_circle(pill_x + 18, pill_y + 15, 7, rgb(255, 190, 60)),
        fill_circle(pill_x + 18, pill_y + 15, 3, rgb(255, 244, 170)),
    }
    let coin_color: u32 = rgb(255, 228, 160);
    app.number(pill_x + pill_w - 12 - number_width(w.coins, 2), pill_y + 8, w.coins, coin_color, 2);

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
        draw_ware_cell(app, w, ware, x, y);
        if !w.shop_ready && app.input.clicked && app.hovered(x, y, 280, 140) {
            shop_try_buy(w, app, ware);
        }
        ware += 1;
    }

    // Sell shelf: every owned card shown with its title and resale value.
    let {shelf_x: i64 = 44, shelf_y: i64 = 388, shelf_w: i64 = 872, shelf_h: i64 = 170};
    app.{
        fill_rect(shelf_x, shelf_y, shelf_w, shelf_h, rgb(16, 14, 24)),
        rect(shelf_x, shelf_y, shelf_w, shelf_h, rgb(92, 72, 60)),
        fill_rect(shelf_x, shelf_y, shelf_w, 2, rgb(74, 170, 130)),
        text_size(1),
        text(shelf_x + 16, shelf_y + 12, "SELL CARDS", rgb(140, 224, 196)),
        text(shelf_x + shelf_w - 16 - 126, shelf_y + 12, "CLICK TO SELL", rgb(196, 140, 165)),
    }
    if w.owned_count <= 0 {
        app.text_centered(WIDTH / 2, shelf_y + 80, "NO CARDS TO SELL YET", rgb(190, 130, 155));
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
        var {sell_face: u32 = rgb(12, 18, 32), sell_edge: u32 = rgb(48, 62, 92)};
        if sell_hot {
            sell_face = rgb(28, 42, 70);
            sell_edge = rgb(220, 230, 150);
        }
        app.{
            fill_rect(sx, sy, 130, 52, sell_face),
            rect(sx, sy, 130, 52, sell_edge),
            fill_rect(sx, sy, 3, 52, rarity_color(card_rarity(card))),
        }
        draw_card_icon_small(app, card, sx + 22, sy + 26);
        app.{
            text_size(1),
            text(sx + 44, sy + 10, card_title(card), if sell_hot { rgb(255, 235, 245) } else { rgb(215, 210, 228) }),
            fill_circle(sx + 44, sy + 35, 4, rgb(255, 190, 60)),
            number(sx + 52, sy + 29, card_sell_price(card), rgb(255, 244, 180), 1),
        }
        if !w.shop_ready && sell_hot && app.input.clicked {
            let sold_ok: bool = sell_card(w, sell_slot) == 0;
            if sold_ok {
                audio::sfx(app, audio::COIN);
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
        audio::sfx(app, audio::UI_MOVE);
    }
    if go_right && w.shop_focus < SHOP_WARES - 1 {
        w.shop_focus += 1;
        audio::sfx(app, audio::UI_MOVE);
    }
    if go_up && w.shop_focus >= 3 {
        w.shop_focus -= 3;
        audio::sfx(app, audio::UI_MOVE);
    }
    if go_down && w.shop_focus < 3 {
        w.shop_focus += 3;
        audio::sfx(app, audio::UI_MOVE);
    }
    if !w.shop_ready && app.just_pressed(ACTION_ACCEPT) {
        shop_try_buy(w, app, w.shop_focus);
    }

    app.{
        text_size(1),
        text_centered(WIDTH / 2, HEIGHT - 74, "ARROWS SELECT - ENTER BUY - ESC BACK", rgb(150, 150, 180)),
    }
    let back_flags: i64 = button_sized(app, WIDTH / 2, HEIGHT - 56, "BACK", 140);
    if !w.shop_ready && (button_clicked(back_flags) || app.just_pressed(ACTION_MENU) || app.just_pressed(ACTION_QUIT) || app.just_pressed(ACTION_USE)) {
        w.shop_active = false;
        audio::sfx(app, audio::UI_BACK);
        ret;
    }
    w.shop_ready = false;
}

pub fn draw_menu(app: &mut App, w: &mut World) {
    app.gradient(rgb(8, 10, 30), rgb(22, 12, 46));
    draw_stars(app, &w.star_x, &w.star_y, &w.star_phase);

    var title_bob: i64 = (sin(app.time * 1.4) * 6.0) as i64;
    app.{
        text_size(5),
        text_centered(WIDTH / 2, 92 + title_bob + 3, "ORB DRIFT", rgb(22, 40, 90)),
        text_centered(WIDTH / 2, 92 + title_bob, "ORB DRIFT", rgb(96, 240, 250)),
        text_size(1),
        text_centered(WIDTH / 2, 160, "A PROTEA 2D ENGINE DEMO", rgb(150, 170, 220)),
        line(WIDTH / 2 - 180, 180, WIDTH / 2 + 110, 180, rgb(60, 110, 180)),
    }

    app.text_size(2);
    // One fixed size for the whole menu: the four entries are a single stack.
    let {
        menu_w: i64 = 260,
        start_y: i64 = 244,
        start_flags: i64 = button_sized(app, WIDTH / 2, start_y, "START", menu_w)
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
            face: u32 = rgb(14, 20, 40),
            edge: u32 = rgb(46, 60, 96),
            label: u32 = rgb(150, 170, 210)
        };
        if selected {
            face = rgb(28, 88, 130);
            edge = rgb(120, 230, 250);
            label = rgb(240, 252, 255);
        }
        if hot {
            edge = rgb(200, 245, 255)
        }
        app.{
            fill_rect(box_x, fps_y, fps_w, fps_h, face),
            rect(box_x, fps_y, fps_w, fps_h, edge),
            text_size(2),
        }
        let cap_label: &str = match cap {
            0 => "MAX",
            60 => "60",
            _ => "30",
        };
        app.{
            text_centered(box_x + fps_w / 2, fps_y + 5, cap_label, label),
            text_size(1),
        }
        if hot && app.input.clicked {
            app.set_fps_cap(cap);
            audio::sfx(app, audio::UI_FPS_CAP);
        }
        fps_slot += 1;
    }

    app.text_size(1);
    w.music_volume = draw_volume_row(app, "MUSIC", w.music_volume, 24, rgb(120, 210, 255));
    w.sfx_volume = draw_volume_row(app, "SFX", w.sfx_volume, 52, rgb(255, 210, 120));
    if draw_mute_toggle(app, 24, w.music_muted, rgb(120, 210, 255)) {
        w.music_muted = !w.music_muted
    }
    if draw_mute_toggle(app, 52, w.sfx_muted, rgb(255, 210, 120)) {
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
        cards_flags: i64 = button_sized(app, WIDTH / 2, cards_y, "CARDS", menu_w),
        music_flags: i64 = button_sized(app, WIDTH / 2, music_y, "MUSIC", menu_w),
        quit_flags: i64 = button_sized(app, WIDTH / 2, quit_y, "QUIT", menu_w)
    };

    let {
        menu_up: bool = app.just_pressed(ACTION_UP) || app.just_pressed(ACTION_FIRE_UP),
        menu_down: bool = app.just_pressed(ACTION_DOWN) || app.just_pressed(ACTION_FIRE_DOWN)
    };
    if menu_up && w.menu_focus > 0 {
        w.menu_focus -= 1;
        audio::sfx(app, audio::UI_MOVE);
    }
    if menu_down && w.menu_focus < 3 {
        w.menu_focus += 1;
        audio::sfx(app, audio::UI_MOVE);
    }
    let hot_now: i64 = if button_hovered(start_flags) { 0 } else if button_hovered(cards_flags) { 1 } else if button_hovered(music_flags) { 2 } else if button_hovered(quit_flags) { 3 } else { -1 };
    if hot_now != w.menu_hot && hot_now >= 0 {
        w.menu_focus = hot_now;
        audio::sfx(app, audio::UI_HOVER);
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
        best_x: i64 = WIDTH - 14 - (number_width(best_value, 1) - 10 - text_width("BEST TIME", 1))
    };
    app.{
        text_size(1),
        text_centered(WIDTH / 2, HEIGHT - 150, "WASD MOVE - MOUSE AIM - LMB SHOOT", rgb(130, 150, 190)),
        text_centered(WIDTH / 2, HEIGHT - 132, "RMB SONAR - E CHEST - 1 2 3 WEAPON", rgb(130, 150, 190)),
        text_centered(WIDTH / 2, HEIGHT - 116, "CLEAR ROOMS - OPEN DOORS - FIND THE BOSS", rgb(110, 130, 175)),
        text_centered(WIDTH / 2, HEIGHT - 100, "AMMO DROPS FROM ENEMIES", rgb(100, 120, 160)),
        text(best_x, best_y, "BEST TIME", rgb(150, 150, 170)),
        number(WIDTH - 14 - (number_width(best_value, 1)), best_y, best_value, rgb(255, 220, 120), 1),
    }

    let activate: i64 = if button_clicked(start_flags) { 0 } else if button_clicked(cards_flags) { 1 } else if button_clicked(music_flags) { 2 } else if button_clicked(quit_flags) { 3 } else if app.just_pressed(ACTION_ACCEPT) { w.menu_focus } else { -1 };
    match activate {
        0 => {
            audio::sfx(app, audio::UI_MENU_START);
            app.go_to(SCENE_PLAY);
        },
        1 => {
            audio::sfx(app, audio::UI_MENU_CODEX);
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
    draw_stars(app, &w.star_x, &w.star_y, &w.star_phase);

    app.{
        text_size(4),
        text_centered(WIDTH / 2, 110, "VICTORY", rgb(120, 240, 180)),
        text_size(1),
        text_centered(WIDTH / 2, 170, "TIME", rgb(160, 170, 200)),
        text_size(3),
        text_centered(WIDTH / 2, 188, "00000", rgb(20, 20, 30)),
    }
    let time_width: i64 = number_width((w.survived as i64), 3);
    app.{
        number(WIDTH / 2 - time_width / 2, 188, w.survived as i64, rgb(255, 255, 255), 3),
        text_size(1),
        text_centered(WIDTH / 2, 228, "BEST TIME", rgb(160, 170, 200)),
        text_size(2),
    }
    let best_width: i64 = number_width((w.best as i64), 2);
    app.number(WIDTH / 2 - best_width / 2, 246, w.best as i64, rgb(255, 215, 120), 2);

    app.text_size(2);
    let {
        retry_x: i64 = WIDTH / 2 - 90,
        menu_x: i64 = WIDTH / 2 + 90,
        button_w: i64 = 150,
        button_y: i64 = 320,
        button_h: i64 = 40,
        retry_flags: i64 = button_sized(app, retry_x, button_y, "RETRY", button_w),
        menu_flags: i64 = button_sized(app, menu_x, button_y, "MENU", button_w)
    };

    let over_hot: i64 = if button_hovered(retry_flags) { 0 } else if button_hovered(menu_flags) { 1 } else { -1 };
    if over_hot != w.menu_hot && over_hot >= 0 {
        w.menu_focus = over_hot;
        audio::sfx(app, audio::UI_MENU_OVER);
    }
    w.menu_hot = over_hot;
    w.menu_focus = if w.menu_focus < 0 { 0 } else if w.menu_focus > 1 { 1 } else { w.menu_focus };

    let {
        over_left: bool = app.just_pressed(ACTION_LEFT) || app.just_pressed(ACTION_FIRE_LEFT),
        over_right: bool = app.just_pressed(ACTION_RIGHT) || app.just_pressed(ACTION_FIRE_RIGHT)
    };
    if over_left && w.menu_focus > 0 {
        w.menu_focus -= 1;
        audio::sfx(app, audio::UI_MOVE);
    }
    if over_right && w.menu_focus < 1 {
        w.menu_focus += 1;
        audio::sfx(app, audio::UI_MOVE);
    }
    let focus_cx: i64 = if w.menu_focus == 0 { retry_x } else { menu_x };
    app.rect(focus_cx - button_w / 2 - 4,
        button_y - 4,
        button_w + 8,
        button_h + 8,
        rgb(150, 240, 255));

    app.{
        text_size(1),
        text_centered(WIDTH / 2, HEIGHT - 140, "A/D OR ARROWS - ENTER - R RETRY - M MENU - ESC QUIT", rgb(140, 150, 180)),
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
