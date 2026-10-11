const http = require("http");
console.log("loading product catalogue into memory...");
const cache = [];
for (let i = 0; i < 40; i++) cache.push(Buffer.alloc(16 * 1024 * 1024, 1));
http.createServer((req, res) => res.end("ok")).listen(process.env.PORT);
