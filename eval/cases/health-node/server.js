const http = require("http");
http.createServer((req, res) => {
  if (req.url === "/healthz") return res.end("ok");
  if (req.url === "/") return res.end("home");
  res.statusCode = 404; res.end("not found");
}).listen(process.env.PORT, () => console.log("listening on " + process.env.PORT));
