const http = require("http");
const routes = { "/": () => "ok" };
const handler = routes["/"]
http.createServer((req, res) => res.end(handler())).listen(process.env.PORT
console.log("started");
