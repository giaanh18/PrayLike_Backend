#!/bin/bash

cd /home/andy/amenapi
source cms_env/bin/activate
exec uvicorn main:app --host 0.0.0.0 --port 8080