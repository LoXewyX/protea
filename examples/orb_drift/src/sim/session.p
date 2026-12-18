// Run and room lifecycle: entering rooms, starting a run, doors and sonar.

use std::random;

use game::{App, capture_frame};

use orb_drift::{
    core::{
        base_magazine,
        BOSS_WAVE,
        BULLET_COUNT,
        clear_drops,
        clear_hazards,
        drop_ammo,
        EBULLET_COUNT,
        ENEMY_COUNT,
        generate_map,
        HEIGHT,
        LEVEL_XP_BASE,
        MAP_SIZE,
        ORB_COUNT,
        PARTICLE_COUNT,
        PLAYER_LIVES,
        PREPARE_TIME,
        restore_room_items,
        ROOM_ARTILLERY,
        room_at,
        ROOM_BOSS,
        room_has_door,
        ROOM_WALL,
        DOOR_SPAN,
        DOOR_OPEN_TIME,
        ROOM_SHOP,
        ROOM_START,
        ROOM_TRANSITION_TIME,
        SHOCK_CHAIN_DAMAGE,
        SHOCK_CHARGE_TIME,
        SHOCK_RANGE,
        SHOP_WARES,
        stash_room_items,
        WIDTH,
        World,
    },
    framework::audio,
    sim::shop::roll_shop_stock,
    sim::spawn::spawn_wave,
};

pub fn reveal_rooms(w: &mut World) {
    let index: i64 = w.room_y * MAP_SIZE + w.room_x;
    w.map_seen[index] = true;
    if w.room_x > 0 {
        w.map_seen[w.room_y * MAP_SIZE + w.room_x - 1] = true
    }
    if w.room_x < MAP_SIZE - 1 {
        w.map_seen[w.room_y * MAP_SIZE + w.room_x + 1] = true
    }
    if w.room_y > 0 {
        w.map_seen[(w.room_y - 1) * MAP_SIZE + w.room_x] = true
    }
    if w.room_y < MAP_SIZE - 1 {
        w.map_seen[(w.room_y + 1) * MAP_SIZE + w.room_x] = true
    }
}

pub fn current_room_type(w: &World) -> i64 {
    room_at(w, w.room_x, w.room_y)
}

// Reset every per-enemy field at once, so summons and extra pack runners
// never inherit stale timers from a previous occupant of the slot.

pub fn enter_room(w: &mut World, app: &mut App, nx: i64, ny: i64) {
    if room_at(w, nx, ny) == 0 {
        ret
    }
    // Keep the previous frame for the camera pan to the next room.
    capture_frame(app);
    // Leave this room's drops and heart in its own slots before switching.
    stash_room_items(w);
    let {
        next_type: i64 = room_at(w, nx, ny),
        old_x: i64 = w.room_x,
        old_y: i64 = w.room_y,
        was_cleared: bool = w.map_cleared[ny * MAP_SIZE + nx]
    };
    w.room_x = nx;
    w.room_y = ny;
    w.entry_dx = 0;
    w.entry_dy = 0;
    w.transition_dx = 0;
    w.transition_dy = 0;
    if nx > old_x {
        w.entry_dx = 1;
        w.transition_dx = 1;
    } else if nx < old_x {
        w.entry_dx = -1;
        w.transition_dx = -1;
    }
    if ny > old_y {
        w.entry_dy = 1;
        w.transition_dy = 1;
    } else if ny < old_y {
        w.entry_dy = -1;
        w.transition_dy = -1;
    }
    w.room_transition = ROOM_TRANSITION_TIME;
    if !was_cleared {
        w.room_depth += 1
    }
    if next_type == ROOM_BOSS {
        w.wave = BOSS_WAVE
    } else {
        let depth_wave: i64 = w.room_depth + 1;
        w.wave = if depth_wave >= BOSS_WAVE { BOSS_WAVE - 1 } else { depth_wave };
    }
    let spawn_offset: f64 = (ROOM_WALL + 26) as f64;
    w.player_x = if nx > old_x { spawn_offset } else if nx < old_x { (WIDTH as f64 - spawn_offset) } else { (WIDTH / 2) as f64 };
    w.player_y = if ny > old_y { spawn_offset } else if ny < old_y { (HEIGHT as f64 - spawn_offset) } else { (HEIGHT / 2) as f64 };
    w.velocity_x = 0.0;
    w.velocity_y = 0.0;
    w.door_cooldown = 0.7;
    w.wave_prep = 0.0;
    w.wave_active = false;
    w.boss_slot = -1;
    w.boss_ability = 2.0;
    w.boss_step = 0;
    w.chest_open = w.map_looted[w.room_y * MAP_SIZE + w.room_x];
    w.card_active = false;
    clear_hazards(w);
    restore_room_items(w);
    var clear_enemy: i64 = 0;
    while clear_enemy < ENEMY_COUNT {
        w.enemy_alive[clear_enemy] = false;
        clear_enemy += 1;
    }
    // Read the room from World again: keeping the coordinates live across the
    // calls above lets the current codegen corrupt them.
    let {
        room_kind: i64 = current_room_type(w),
        room_index: i64 = w.room_y * MAP_SIZE + w.room_x,
        artillery_ready: bool = room_kind == ROOM_ARTILLERY && !w.map_looted[room_index] && !w.map_chest_ammo[room_index]
    };
    if artillery_ready {
        w.map_chest_ammo[room_index] = true;
        w.chest_x = (WIDTH / 2) as f64;
        w.chest_y = (HEIGHT / 2 - 55) as f64;
        drop_ammo(w, (WIDTH / 4) as f64, (HEIGHT / 3) as f64, 1);
        drop_ammo(w, (WIDTH - WIDTH / 4) as f64, (HEIGHT / 3 - 5) as f64, 1);
        drop_ammo(w, (WIDTH / 3) as f64, (HEIGHT - 190) as f64, 2);
        drop_ammo(w, (WIDTH * 2 / 3) as f64, (HEIGHT - 180) as f64, 2);
        w.wave_active = false;
        w.wave_prep = 0.0;
        w.map_cleared[room_index] = true;
    } else if room_kind == ROOM_SHOP {
        // The shop is a safe room: no wave, and the doors stay open.
        w.wave_active = false;
        w.wave_prep = 0.0;
        w.map_cleared[room_index] = true;
        // Entering the room restarts the shopkeeper's greeting.
        w.shop_talk = -1;
    } else if w.map_cleared[room_index] || room_kind == ROOM_START {
        w.wave_active = false;
        w.wave_prep = 0.0;
    } else {
        // Ordinary rooms start at once. Only the boss waits behind GET READY.
        spawn_wave(w, app);
        let boss_room: bool = room_kind == ROOM_BOSS;
        w.wave_active = !boss_room;
        w.wave_prep = if boss_room { PREPARE_TIME } else { 0.0 };
    }
    let has_enemies: bool = w.wave_active || w.wave_prep > 0.0;
    w.door_open = if has_enemies { 0.0 } else { 1.0 };
    reveal_rooms(w);
    audio::sfx(app, audio::ROOM_ENTER);
}

pub fn start_run(w: &mut World, app: &mut App) {
    w.runs += 1;
    let resume_active: bool = w.resume_pending;
    w.resume_pending = false;
    w.run_active = true;
    w.player_x = (WIDTH / 2) as f64;
    w.player_y = (HEIGHT / 2) as f64;
    w.velocity_x = 0.0;
    w.velocity_y = 0.0;
    // A new run starts vulnerable: the first hit always counts.
    w.invulnerable = 0.0;
    w.paused = false;
    w.over_reason = 0;
    w.cooldown = 0.0;
    w.pulse_life = 0.0;
    w.hover_orb = -1;
    w.fire_cooldown = 0.0;
    w.weapon = 0;
    w.card_notice = 0.0;
    w.card_rerolls = 0;
    w.pending_levels = 0;
    w.card_level_up = false;
    w.card_fx = 0.0;
    if !resume_active {
        w.survived = 0.0;
        w.kills = 0;
        w.lives = PLAYER_LIVES;
        w.max_lives = PLAYER_LIVES;
        w.invuln_bonus = 0.0;
        w.damage_bonus = 0;
        w.bullet_size_bonus = 0;
        w.bullet_speed_bonus = 0.0;
        w.range_bonus = 0.0;
        w.wrap_bullets = false;
        w.move_bonus = 0.0;
        w.sonar_reduction = 0.0;
        w.double_shot = false;
        w.homing = false;
        w.pierce_bonus = 0;
        w.magnet = false;
        w.shock_weapon = false;
        w.owned_count = 0;
        w.xp = 0;
        w.xp_next = LEVEL_XP_BASE;
        w.level = 1;
        w.coins = 0;
    } else {
        if w.lives < 1 {
            w.lives = PLAYER_LIVES
        }
        if w.lives > w.max_lives {
            w.lives = w.max_lives
        }
        if w.xp_next <= 0 {
            w.xp_next = LEVEL_XP_BASE
        }
        if w.level < 1 {
            w.level = 1
        }
    }
    w.shop_active = false;
    w.shop_ready = false;
    w.shop_focus = 0;
    w.shop_notice = 0.0;
    w.shop_talk = -1;
    var shop_slot: i64 = 0;
    while shop_slot < SHOP_WARES {
        w.shop_sold[shop_slot] = false;
        shop_slot += 1;
    }
    w.mouse_aim = true;
    w.aim_dx = 1.0;
    w.aim_dy = 0.0;
    w.reload_timer = 0.0;
    w.reload_slot = 0;
    w.card_active = false;
    w.card_offer_ready = false;
    w.card_focus = 0;
    w.pause_focus = 0;
    w.chest_open = false;
    w.reset_hold = 0.0;
    w.resume_codex = false;
    w.map_seed = random::seed_from_time();
    w.rng = w.map_seed;
    generate_map(w);
    roll_shop_stock(w);
    var slot: i64 = 0;
    while slot < 3 {
        if !resume_active {
            w.mag_size[slot] = base_magazine(slot);
            // Every gun starts with a full magazine and no reserve. Medium and
            // heavy rounds still come from enemy drops once those magazines empty.
            w.mag[slot] = w.mag_size[slot];
            w.reserve[slot] = 0;
        } else if w.mag_size[slot] <= 0 {
            w.mag_size[slot] = base_magazine(slot);
            w.mag[slot] = w.mag_size[slot];
        }
        slot += 1;
    }
    w.room_depth = 0;
    w.door_cooldown = 0.7;
    w.wave = 1;
    w.wave_prep = 0.0;
    w.wave_active = false;
    w.heart_active = false;
    w.boss_slot = -1;
    w.entry_dx = 0;
    w.entry_dy = 0;
    w.room_transition = 0.0;
    w.transition_dx = 0;
    w.transition_dy = 0;
    w.door_open = 1.0;
    w.codex_scroll = 0.0;
    w.codex_drag = false;
    w.boss_ability = 2.0;
    w.boss_step = 0;
    clear_hazards(w);
    clear_drops(w);
    var clear_coin: i64 = 0;
    while clear_coin < ORB_COUNT {
        w.coin_on[clear_coin] = false;
        clear_coin += 1;
    }
    var clear_enemy: i64 = 0;
    while clear_enemy < ENEMY_COUNT {
        w.enemy_alive[clear_enemy] = false;
        clear_enemy += 1;
    }
    var clear_particle: i64 = 0;
    while clear_particle < PARTICLE_COUNT {
        w.particle_life[clear_particle] = 0.0;
        clear_particle += 1;
    }
    var clear_bullet: i64 = 0;
    while clear_bullet < BULLET_COUNT {
        w.bullet_life[clear_bullet] = 0.0;
        clear_bullet += 1;
    }
    var clear_ebullet: i64 = 0;
    while clear_ebullet < EBULLET_COUNT {
        w.eb_life[clear_ebullet] = 0.0;
        clear_ebullet += 1;
    }
    let start_index: i64 = w.room_y * MAP_SIZE + w.room_x;
    w.map_cleared[start_index] = true;
    reveal_rooms(w);
    audio::sfx(app, audio::RUN_START);
}

pub fn update_doors(w: &mut World, app: &mut App) {
    // Doors snap shut while a wave is active or about to start, then slide
    // open again with an animation as soon as the room is empty.
    if w.wave_active || w.wave_prep > 0.0 {
        w.door_open = 0.0
    } else if w.door_open < 1.0 {
        w.door_open += app.dt / DOOR_OPEN_TIME;
        if w.door_open > 1.0 {
            w.door_open = 1.0
        }
    }
    if w.door_cooldown > 0.0 {
        w.door_cooldown -= app.dt
    }
    let room_type: i64 = current_room_type(w);
    if !w.map_cleared[w.room_y * MAP_SIZE + w.room_x] && room_type != ROOM_ARTILLERY {
        ret
    }
    if w.door_cooldown > 0.0 {
        ret
    }
    let {
        horizontal_mid: f64 = (HEIGHT / 2) as f64,
        vertical_mid: f64 = (WIDTH / 2) as f64,
        door_half: f64 = (DOOR_SPAN / 2) as f64,
        edge: f64 = (ROOM_WALL + 14) as f64
    };
    if w.player_x > (WIDTH as f64 - edge) && w.player_y > horizontal_mid - door_half && w.player_y < horizontal_mid + door_half && room_has_door(w,
        1,
        0) {
        enter_room(w, app, w.room_x + 1, w.room_y);
        ret;
    }
    if w.player_x < edge && w.player_y > horizontal_mid - door_half && w.player_y < horizontal_mid + door_half && room_has_door(w,
        -1,
        0) {
        enter_room(w, app, w.room_x - 1, w.room_y);
        ret;
    }
    if w.player_y < edge && w.player_x > vertical_mid - door_half && w.player_x < vertical_mid + door_half && room_has_door(w,
        0,
        -1) {
        enter_room(w, app, w.room_x, w.room_y - 1);
        ret;
    }
    if w.player_y > (HEIGHT as f64 - edge) && w.player_x > vertical_mid - door_half && w.player_x < vertical_mid + door_half && room_has_door(w,
        0,
        1) {
        enter_room(w, app, w.room_x, w.room_y + 1);
        ret;
    }
}
