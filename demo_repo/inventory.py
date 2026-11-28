# простой складской учёт: остатки храним в словаре артикул -> количество

# создаём пустой склад
def new_stock():
    return {}


# добавляем товар на склад
def receive(stock, sku, quantity):
    if quantity <= 0:
        raise ValueError("приход должен быть положительным")
    stock[sku] = stock.get(sku, 0) + quantity
    return stock[sku]


# отгружаем товар со склада; вернём сколько реально отгрузили
def ship(stock, sku, quantity):
    if quantity <= 0:
        raise ValueError("отгрузка должна быть положительной")
    available = stock.get(sku, 0)
    shipped = min(available, quantity)
    stock[sku] = available - shipped
    return shipped


# сколько единиц артикула осталось
def available(stock, sku):
    return stock.get(sku, 0)


# список артикулов с нулевым остатком
def out_of_stock(stock):
    return sorted(sku for sku, qty in stock.items() if qty == 0)


# суммарное число единиц на складе
def total_units(stock):
    return sum(stock.values())


# резерв: уменьшаем доступный остаток, не удаляя запись
def reserve(stock, sku, quantity):
    if stock.get(sku, 0) < quantity:
        raise ValueError("недостаточно товара для резерва")
    stock[sku] -= quantity
    return stock[sku]
