import sys


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--ozon-schedule-worker":
        if len(sys.argv) != 3:
            return 2
        from ozon_app.demand_worker import worker_main
        return worker_main(sys.argv[2])
    from ozon_app.report_totals import run_app
    run_app()
    return 0


if __name__ == "__main__":
    sys.exit(main())
