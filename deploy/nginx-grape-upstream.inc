
keepalive_timeout 65s;
proxy_http_version 1.1;
proxy_set_header Connection "";

proxy_next_upstream error timeout http_502 http_503;
proxy_next_upstream_tries 2;
proxy_next_upstream_timeout 10s;