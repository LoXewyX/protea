// Orb Drift — a small arcade game built on the game module.
//
//   cd examples/orb_drift && ../../protea.py build --release
//   ./target/release/orb_drift
//
// WASD moves, the arrow keys shoot in their direction, 1/2/3 switch weapon,
// R reloads, Enter emits a sonar pulse, E opens chests or talks to the
// shopkeeper, Escape pauses, and the mouse hovers enemies to read their health.
// Ten rooms form a run generated from a seed; the last one is the boss. One
// room is a shop with a counter of gear and cards. Clearing a room opens its
// doors. Yellow and red ammo drops feed the two limited guns while the light
// gun stays infinite; the artillery room has a chest with one free high-tier
// card. Holding R for a moment starts a fresh run.
//
// The entry point only wires the frame loop. Domain rules live in `core.p`,
// simulation in `sim/`, presentation in `ui/`, and reusable pieces in
// `framework/`; see docs/ARCHITECTURE.md for the dependency direction.

use std::{array::new as arr, random};

use game::{App, empty_app, SCENE_MENU, SCENE_PLAY, SCENE_OVER};

use orb_drift::{
    core::{
        BULLET_COUNT,
        EBULLET_COUNT,
        ENEMY_COUNT,
        HEIGHT,
        init_world,
        LASER_COUNT,
        MAP_SIZE,
        METEOR_COUNT,
        ORB_COUNT,
        PARTICLE_COUNT,
        PLAYER_LIVES,
        ROOM_BOSS,
        SCENE_CODEX,
        SCENE_MUSIC,
        STAR_COUNT,
        WALL_COUNT,
        WIDTH,
        World,
    },
    framework::audio,
    music,
    progress::{
        load_into,
        save_from,
    },
    sim::combat::update_play,
    sim::render::draw_play,
    sim::session::{
        current_room_type,
        start_run,
    },
    ui::screens::{
        draw_codex,
        draw_menu,
        draw_victory,
    },
    ui::music_editor::draw_music_editor,
};

fn main() -> error? {
    var {
        menu_score: i64[] = arr<i64>(12800),
        combat_score: i64[] = arr<i64>(12800),
        boss_score: i64[] = arr<i64>(12800)
    };
    music::load_or_install(&mut menu_score, &mut combat_score, &mut boss_score);
    var app: App = empty_app();
    let failure: error? = app.open_fullscreen(WIDTH, HEIGHT, "Protea Orb Drift");
    if failure != null {
        ret failure
    }
    app.scene = SCENE_MUSIC;
    app.next_scene = SCENE_MUSIC;
    var w: World = World {
        rng: random::seed_from_time(),
        best: 0.0,
        best_kills: 0,
        survived: 0.0,
        kills: 0,
        run_active: false,
        fps_smooth: 60.0,
        player_x: 480.0,
        player_y: 320.0,
        velocity_x: 0.0,
        velocity_y: 0.0,
        lives: PLAYER_LIVES,
        coins: 0,
        invulnerable: 0.0,
        paused: false,
        over_reason: 0,
        cooldown: 0.0,
        pulse_x: 0.0,
        pulse_y: 0.0,
        pulse_life: 0.0,
        hover_orb: -1,
        menu_hot: -1,
        menu_focus: 0,
        fire_cooldown: 0.0,
        weapon: 0,
        wave: 1,
        wave_prep: 0.0,
        wave_active: false,
        heart_active: false,
        heart_x: 480.0,
        heart_y: 320.0,
        boss_slot: -1,
        boss_ability: 2.0,
        boss_step: 0,
        laser_phase: arr<i64>(LASER_COUNT),
        laser_timer: arr<f64>(LASER_COUNT),
        laser_y: arr<f64>(LASER_COUNT),
        orb_x: arr<f64>(ORB_COUNT),
        orb_y: arr<f64>(ORB_COUNT),
        orb_phase: arr<f64>(ORB_COUNT),
        orb_kind: arr<i64>(ORB_COUNT),
        orb_amount: arr<i64>(ORB_COUNT),
        coin_on: arr<bool>(ORB_COUNT),
        coin_x: arr<f64>(ORB_COUNT),
        coin_y: arr<f64>(ORB_COUNT),
        coin_amount: arr<i64>(ORB_COUNT),
        enemy_x: arr<f64>(ENEMY_COUNT),
        enemy_y: arr<f64>(ENEMY_COUNT),
        enemy_health: arr<i64>(ENEMY_COUNT),
        enemy_max: arr<i64>(ENEMY_COUNT),
        enemy_kind: arr<i64>(ENEMY_COUNT),
        enemy_flash: arr<f64>(ENEMY_COUNT),
        enemy_stun: arr<f64>(ENEMY_COUNT),
        enemy_fire: arr<f64>(ENEMY_COUNT),
        enemy_alive: arr<bool>(ENEMY_COUNT),
        enemy_charge: arr<f64>(ENEMY_COUNT),
        enemy_shock_jumped: arr<bool>(ENEMY_COUNT),
        enemy_beam_charge: arr<f64>(ENEMY_COUNT),
        enemy_beam_life: arr<f64>(ENEMY_COUNT),
        enemy_beam_y: arr<f64>(ENEMY_COUNT),
        enemy_warp_x: arr<f64>(ENEMY_COUNT),
        enemy_warp_y: arr<f64>(ENEMY_COUNT),
        enemy_warp_timer: arr<f64>(ENEMY_COUNT),
        enemy_push_x: arr<f64>(ENEMY_COUNT),
        enemy_push_y: arr<f64>(ENEMY_COUNT),
        enemy_push_from_x: arr<f64>(ENEMY_COUNT),
        enemy_push_from_y: arr<f64>(ENEMY_COUNT),
        enemy_push_life: arr<f64>(ENEMY_COUNT),
        enemy_minion: arr<bool>(ENEMY_COUNT),
        bullet_x: arr<f64>(BULLET_COUNT),
        bullet_y: arr<f64>(BULLET_COUNT),
        bullet_vx: arr<f64>(BULLET_COUNT),
        bullet_vy: arr<f64>(BULLET_COUNT),
        bullet_life: arr<f64>(BULLET_COUNT),
        bullet_weapon: arr<i64>(BULLET_COUNT),
        bullet_damage: arr<i64>(BULLET_COUNT),
        bullet_hit: arr<i64>(BULLET_COUNT),
        eb_x: arr<f64>(EBULLET_COUNT),
        eb_y: arr<f64>(EBULLET_COUNT),
        eb_vx: arr<f64>(EBULLET_COUNT),
        eb_vy: arr<f64>(EBULLET_COUNT),
        eb_life: arr<f64>(EBULLET_COUNT),
        eb_bounce: arr<i64>(EBULLET_COUNT),
        meteor_x: arr<f64>(METEOR_COUNT),
        meteor_y: arr<f64>(METEOR_COUNT),
        meteor_timer: arr<f64>(METEOR_COUNT),
        meteor_active: arr<bool>(METEOR_COUNT),
        wall_x: arr<f64>(WALL_COUNT),
        wall_y: arr<f64>(WALL_COUNT),
        wall_life: arr<f64>(WALL_COUNT),
        wall_health: arr<i64>(WALL_COUNT),
        wall_orbit: arr<f64>(WALL_COUNT),
        particle_x: arr<f64>(PARTICLE_COUNT),
        particle_y: arr<f64>(PARTICLE_COUNT),
        particle_vx: arr<f64>(PARTICLE_COUNT),
        particle_vy: arr<f64>(PARTICLE_COUNT),
        particle_life: arr<f64>(PARTICLE_COUNT),
        particle_tint: arr<u32>(PARTICLE_COUNT),
        star_x: arr<f64>(STAR_COUNT),
        star_y: arr<f64>(STAR_COUNT),
        star_phase: arr<f64>(STAR_COUNT),
        orb_life: arr<f64>(ORB_COUNT),
        mag: arr<i64>(3),
        mag_size: arr<i64>(3),
        reserve: arr<i64>(3),
        reload_timer: 0.0,
        reload_slot: 0,
        map_room: arr<i64>(25),
        map_seen: arr<bool>(25),
        map_cleared: arr<bool>(25),
        map_looted: arr<bool>(25),
        map_chest_ammo: arr<bool>(25),
        room_x: 2,
        room_y: 2,
        room_depth: 0,
        door_cooldown: 0.0,
        door_open: 1.0,
        map_seed: 0,
        max_lives: PLAYER_LIVES,
        damage_bonus: 0,
        bullet_size_bonus: 0,
        bullet_speed_bonus: 0.0,
        range_bonus: 0.0,
        wrap_bullets: false,
        move_bonus: 0.0,
        invuln_bonus: 0.0,
        sonar_reduction: 0.0,
        double_shot: false,
        homing: false,
        pierce_bonus: 0,
        magnet: false,
        shock_weapon: false,
        card_notice: 0.0,
        card_rerolls: 0,
        card_active: false,
        card_offer_ready: false,
        card_focus: 0,
        pause_focus: 0,
        music_volume: 65,
        sfx_volume: 80,
        music_muted: false,
        sfx_muted: false,
        owned_cards: arr<i64>(12),
        owned_count: 0,
        xp: 0,
        xp_next: 40,
        level: 1,
        pending_levels: 0,
        card_level_up: false,
        card_fx: 0.0,
        card_fx_card: 0,
        shop_active: false,
        fire_hold: false,
        shop_ready: false,
        shop_focus: 0,
        shop_sold: arr<bool>(6),
        shop_notice: 0.0,
        shop_card: arr<i64>(3),
        shop_talk: 0,
        mouse_aim: true,
        aim_dx: 1.0,
        aim_dy: 0.0,
        card_choice: arr<i64>(3),
        chest_open: false,
        chest_x: (WIDTH / 2) as f64,
        chest_y: (HEIGHT / 2 - 55) as f64,
        reset_hold: 0.0,
        resume_codex: false,
        room_orb_x: arr<f64>(MAP_SIZE * MAP_SIZE * ORB_COUNT),
        room_orb_y: arr<f64>(MAP_SIZE * MAP_SIZE * ORB_COUNT),
        room_orb_kind: arr<i64>(MAP_SIZE * MAP_SIZE * ORB_COUNT),
        room_orb_amount: arr<i64>(MAP_SIZE * MAP_SIZE * ORB_COUNT),
        room_orb_on: arr<bool>(MAP_SIZE * MAP_SIZE * ORB_COUNT),
        room_coin_on: arr<bool>(MAP_SIZE * MAP_SIZE * ORB_COUNT),
        room_coin_x: arr<f64>(MAP_SIZE * MAP_SIZE * ORB_COUNT),
        room_coin_y: arr<f64>(MAP_SIZE * MAP_SIZE * ORB_COUNT),
        room_coin_amount: arr<i64>(MAP_SIZE * MAP_SIZE * ORB_COUNT),
        room_heart_on: arr<bool>(MAP_SIZE * MAP_SIZE),
        room_heart_x: arr<f64>(MAP_SIZE * MAP_SIZE),
        room_heart_y: arr<f64>(MAP_SIZE * MAP_SIZE),
        entry_dx: 0,
        entry_dy: 0,
        runs: 0,
        wins: 0,
        editor_track: 0,
        editor_layer: 0,
        editor_section: 0,
        editor_playing: false,
        editor_col: 0,
        editor_row: 60,
        editor_play_start: 0.0,
        editor_sel_on: false,
        editor_sel_dragging: false,
        editor_sel_col0: 0,
        editor_sel_row0: 0,
        editor_sel_col1: 0,
        editor_sel_row1: 0,
        editor_solo_active: false,
        editor_solo_channel: -1,
        editor_saved_enabled_mask: 0,
        editor_last_channel: -1,
        editor_last_channel_time: 0.0,
        editor_scroll: 36,
        editor_scroll_drag: false,
        editor_repeat_code: 0,
        editor_repeat_at: 0.0,
        editor_sel_cells: arr<bool>(16 * 109),
        editor_save_requested: false,
        editor_save_flash: -100.0,
        resume_pending: false,
        editor_hist: arr<i64>(12 * 12800),
        editor_hist_count: 0,
        editor_hist_pos: 0,
        editor_clip_on: false,
        editor_clip_drum: false,
        editor_clip_w: 0,
        editor_clip_h: 0,
        editor_clip_code: arr<i64>(16 * 109),
        editor_clip_len: arr<i64>(16 * 109),
        editor_clip_fx: arr<i64>(16 * 109),
        editor_clip_wave: arr<i64>(16 * 109),
        editor_grid_focus: false,
        editor_help: false,
        room_transition: 0.0,
        transition_dx: 0,
        transition_dy: 0,
        codex_scroll: 0.0,
        codex_drag: false,
    };
    init_world(&mut w);
    load_into(&mut w);

    while app.is_running() {
        app.begin_frame();

        // --- Scene entry ----------------------------------------------------
        if app.scene_changed {
            match app.scene {
                SCENE_PLAY => {
                    if w.resume_codex {
                        // Coming back from the codex keeps the run in place.
                        w.resume_codex = false
                    } else {
                        start_run(&mut w, &mut app);
                    }
                },
                SCENE_OVER => {
                    if w.survived > w.best { w.best = w.survived }
                    if w.kills > w.best_kills { w.best_kills = w.kills }
                    if w.over_reason == 1 { w.wins += 1 }
                    w.run_active = false;
                    let _ = save_from(&w);
                    w.menu_focus = 0;
                    w.menu_hot = -1;
                    audio::sfx(&mut app, audio::GAME_OVER_TITLE);
                },
                _ => {},
            };
        }

        // --- Music ----------------------------------------------------------
        // set_music is idempotent: the worker only restarts when the track
        // changes, so asking every frame is cheap.
        match app.scene {
            SCENE_PLAY => audio::run_music(&mut app, current_room_type(&w) == ROOM_BOSS),
            SCENE_MUSIC => {},
            _ => audio::menu_music(&mut app),
        }
        let {
            music_level: i64 = if w.music_muted { 0 } else { w.music_volume },
            sfx_level: i64 = if w.sfx_muted { 0 } else { w.sfx_volume }
        };
        audio::apply_volumes(music_level, sfx_level);

        // --- Scenes ---------------------------------------------------------
        match app.scene {
            SCENE_MENU => draw_menu(&mut app, &mut w),
            SCENE_CODEX => draw_codex(&mut app, &mut w),
            SCENE_MUSIC => draw_music_editor(&mut app,
                &mut w,
                &mut menu_score,
                &mut combat_score,
                &mut boss_score),
            SCENE_PLAY => {
                update_play(&mut w, &mut app);
                draw_play(&mut w, &mut app);
            },
            SCENE_OVER => draw_victory(&mut app, &mut w),
            _ => {},
        }

        let cursor_visible: bool = app.scene != SCENE_PLAY || w.mouse_aim;
        app.{
            set_cursor_visible(cursor_visible),
            end_frame(),
        }
    }

    let _ = save_from(&w);
    app.close();
}
