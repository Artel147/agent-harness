# считаем цену товара со скидкой
def apply_discount(price, percent):
    # возвращаем цену после скидки
    return price * (1 - percent / 100)
