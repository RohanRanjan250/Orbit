const http = require("http");
http.createServer((req, res) => res.end("ok")).listen(3000, () => console.log("Server listening on http://0.0.0.0:3000"));
