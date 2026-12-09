#!/bin/zsh
# Stops the local WhatsApp CRM server.
pkill -f "[Pp]ython.* server.py" && echo "WhatsApp CRM stopped." || echo "WhatsApp CRM was not running."
