const http = require("http");
const port = process.env.PORT || 3000;
const version = process.env.APP_VERSION || "v1";
http.createServer((req, res) => {
  res.writeHead(200, { "Content-Type": "text/plain" });
  res.end(`hello from node (${version})\n`);
}).listen(port, () => console.log(`listening on ${port}`));
process.on("SIGTERM", () => process.exit(0));
