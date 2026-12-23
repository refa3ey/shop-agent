from database import connect

LOW = 3  # warn the owner when this many or fewer are left


def stock_report(db):
    """Group every size and color under its product, with a status for each."""
    report = {}
    for item in db.execute("SELECT * FROM items ORDER BY name_en, color_en, size"):
        if item["stock"] == 0:
            status = "SOLD OUT"
        elif item["stock"] <= LOW:
            status = "LOW"
        else:
            status = "ok"
        report.setdefault(item["name_en"], []).append(
            {"color": item["color_en"], "size": item["size"],
             "left": item["stock"], "status": status}
        )
    return report


def print_report(report):
    for product, options in report.items():
        available = sum(option["left"] > 0 for option in options)
        pieces = sum(option["left"] for option in options)
        print(f"\n{product}: {pieces} pieces, {available} of {len(options)} options available")
        for option in options:
            print(f"  {option['color']:<7}{option['size']:<10}{option['left']:>3} left   {option['status']}")

    everything = [option for options in report.values() for option in options]
    sold_out = sum(option["status"] == "SOLD OUT" for option in everything)
    low = sum(option["status"] == "LOW" for option in everything)
    print(f"\nNeeds attention: {sold_out} sold out, {low} running low")


if __name__ == "__main__":
    db = connect()
    print_report(stock_report(db))
    db.close()