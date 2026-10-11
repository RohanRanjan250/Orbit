const http = require("http");
const dbUrl = process.env.DATABASE_URL;
if (!dbUrl) {
  console.error("Fatal: missing configuration, cannot connect to the database");
  process.exit(1);
}
http.createServer((req, res) => res.end("ok")).listen(process.env.PORT);
