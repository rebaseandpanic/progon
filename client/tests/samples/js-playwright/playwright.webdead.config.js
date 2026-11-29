// The sample's config with a web server that exits before it is ready (code 37): the run cannot start its tests.
// @ts-check
const base = require("./playwright.config.js");

module.exports = { ...base, webServer: { ...base.webServer, command: "node -e \"process.exit(37)\"" } };
