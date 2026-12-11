// Starter template for a Protea game.
//
// Copy this file into your project next to a Protea.toml like:
//
//   [package]
//   name = "my_game"
//   main = "game.p"
//
//   [build]
//   std-path = "path/to/protea/lib"
//
//
// The engine owns the window, the frame loop, input, fades and audio. Games
// only draw the current scene and change state.

use std::gfx;
use game;

const SCENE_MENU: i64 = 0;
const SCENE_PLAY: i64 = 1;

fn main() -> error? {
    var app: App = game::empty_app();
    let failure: error? = game::open(&mut app, 640, 400, "My Game");
    if failure != null {
        ret failure;
    }

    var player_x: f64 = 320.0;
    var player_y: f64 = 220.0;
    var score: i64 = 0;

    while game::running(&app) {
        game::begin_frame(&mut app);

        if app.scene_changed && app.scene == SCENE_PLAY {
            player_x = 320.0;
            player_y = 220.0;
            score = 0;
        }

        if app.scene == SCENE_MENU {
            game::clear(&mut app, gfx::rgb(12, 14, 28));
            game::text_size(&mut app, 2);
            game::text_centered(&mut app, 320, 120, "MY GAME", gfx::rgb(255, 255, 255));
            game::text_size(&mut app, 1);
            game::text_centered(&mut app, 320, 160, "WASD TO MOVE", gfx::rgb(140, 150, 180));
            if game::button(&mut app, 250, 220, 140, "START") {
                game::go_to(&mut app, SCENE_PLAY);
                game::beep(&mut app, 660.0, 60, 1800);
            }
        } else {
            let speed: f64 = 240.0;
            if game::down(&app, game::ACTION_LEFT) { player_x -= speed * app.dt; }
            if game::down(&app, game::ACTION_RIGHT) { player_x += speed * app.dt; }
            if game::down(&app, game::ACTION_UP) { player_y -= speed * app.dt; }
            if game::down(&app, game::ACTION_DOWN) { player_y += speed * app.dt; }

            game::clear(&mut app, gfx::rgb(12, 14, 28));
            let hot: bool = game::hovered(&app, player_x as i64 - 16, player_y as i64 - 16, 32, 32);
            if hot {
                game::circle(&mut app, player_x as i64, player_y as i64, 22, gfx::rgb(255, 255, 255));
                if app.input.clicked {
                    score += 1;
                    game::beep(&mut app, 880.0, 35, 1400);
                }
            }
            game::fill_circle(&mut app, player_x as i64, player_y as i64, 16, gfx::rgb(90, 235, 190));
            game::text(&mut app, 20, 20, "SCORE", gfx::rgb(150, 160, 190));
            game::number(&mut app, 20, 36, score, gfx::rgb(255, 255, 255), 2);
            if game::just_pressed(&app, game::ACTION_CANCEL) {
                game::go_to(&mut app, SCENE_MENU);
            }
        }

        game::end_frame(&mut app);
    }

    game::close(&mut app);
    ret null;
}
