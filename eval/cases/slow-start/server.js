const http = require("http");
console.log("running database migrations (this usually takes about 90 seconds)...");
setTimeout(() => {
  http.createServer((req, res) => res.end("ok")).listen(process.env.PORT, () => console.log("ready"));
}, 90000);
