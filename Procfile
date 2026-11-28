web: sh -c "python manage.py collectstatic --noinput && python manage.py migrate && daphne -b 0.0.0.0 -p ${PORT:-8000} config.asgi:application"
