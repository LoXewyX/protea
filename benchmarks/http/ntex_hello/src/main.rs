// Rust side of the comparison: ntex, the framework leading the Rust HTTP/1.1
// leaderboards above actix-web, returning the same body as the Protea servers.
use ntex::web;

#[web::get("/")]
async fn hello() -> impl web::Responder {
    web::HttpResponse::Ok().body("Hello, World!")
}

#[ntex::main]
async fn main() -> std::io::Result<()> {
    let port: u16 = std::env::var("NTEX_PORT")
        .ok()
        .and_then(|value| value.parse().ok())
        .unwrap_or(8083);
    let workers: usize = std::env::var("NTEX_WORKERS")
        .ok()
        .and_then(|value| value.parse().ok())
        .unwrap_or(0);

    let mut server = web::HttpServer::new(|| async { web::App::new().service(hello) });
    if workers > 0 {
        server = server.workers(workers);
    }
    server.bind(("127.0.0.1", port))?.run().await
}
