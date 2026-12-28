"""Answers questions about the road network on this computer, for matching traffic points to roads"""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import valhalla

ACTIONS = ('trace_attributes', 'locate')


def make_handler(tiles):
    """
    Makes the class that answers requests

    Arguments
    ---------
        - tiles (str): path of the unpacked road data

    Returns
    -------
        - type: the request handler
    """
    config = valhalla.get_config(tile_extract=tiles, tile_dir='')
    config['mjolnir']['logging'] = {'type': ''}
    actors = threading.local()

    class Handler(BaseHTTPRequestHandler):
        """Passes a request to the route planner"""
        protocol_version = 'HTTP/1.1'


        def log_message(self, *arguments):
            """Keeps the requests out of the log"""


        def answer(self, status, body):
            """
            Sends an answer

            Arguments
            ---------
                - status (int): the HTTP status
                - body (str): the JSON text
            """
            content = body.encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)


        def do_GET(self):
            """Tells that the planner is ready"""
            self.answer(200, '{}')


        def do_POST(self):
            """Answers one question"""
            body = self.rfile.read(int(self.headers['Content-Length'])).decode()
            action = self.path.strip('/')
            if action not in ACTIONS:
                self.answer(404, '{}')
                return
            if not hasattr(actors, 'actor'):
                actors.actor = valhalla.Actor(config)
            try:
                result = getattr(actors.actor, action)(body)
                self.answer(200, result if isinstance(result, str) else json.dumps(result))
            except Exception as error:
                self.answer(400, json.dumps({'error': str(error)[:300]}))

    return Handler


class Planner(ThreadingHTTPServer):
    """The server, which takes it calmly when the asker leaves"""


    def handle_error(self, request, client_address):
        """
        Reports an error, unless the connection just ended

        Arguments
        ---------
            - request (socket): the connection
            - client_address (tuple): who asked
        """
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


if __name__ == '__main__':
    Planner(('127.0.0.1', int(sys.argv[2])), make_handler(sys.argv[1])).serve_forever()
