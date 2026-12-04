const http = require('node:http');
http.createServer((req, res) => {
  res.setHeader('Content-Type', 'application/json');
  if (req.method === 'GET' && req.url === '/api/sessions') {
    res.writeHead(503); res.end(JSON.stringify({ message: 'Injected Jupyter unavailability' }));
  } else if (req.method === 'POST' && req.url === '/api/sessions') {
    // A real upstream might create a resource before returning an error. The
    // caller cannot infer non-execution from this response and must reconcile.
    res.writeHead(502); res.end(JSON.stringify({ message: 'Injected unconfirmed mutation' }));
  } else {
    res.writeHead(501); res.end(JSON.stringify({ message: 'Outside this fault contract' }));
  }
}).listen(process.env.PORT);
