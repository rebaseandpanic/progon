// A tiny web app for the tests: a page, and an endpoint that is not ready on the first call of each project (for the
// flaky test).
const http = require("node:http");

const calls = {};
http.createServer((request, response) => {
  const url = new URL(request.url, "http://localhost");
  if (url.pathname === "/flaky") {
    const project = url.searchParams.get("project");
    calls[project] = (calls[project] || 0) + 1;
    response.writeHead(200, { "content-type": "text/plain" });
    response.end(calls[project] === 1 ? "not yet" : "ready");
    return;
  }
  response.writeHead(200, { "content-type": "text/html" });
  response.end("<!doctype html><title>Sample</title><h1>Hello</h1>" +
    "<button onclick=\"document.querySelector('h1').textContent = 'Clicked'\">Go</button>");
}).listen(4173, "127.0.0.1");
