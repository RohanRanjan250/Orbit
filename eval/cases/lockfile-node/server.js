require("http").createServer((q,s)=>s.end(require("ms")("1h")+"")).listen(process.env.PORT)
