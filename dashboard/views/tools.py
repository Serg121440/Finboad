"""Доп. инструменты — отдельная вкладка, основной экран остаётся финансовым результатом."""

import streamlit as st

from dashboard.theme import card
from dashboard.views import pricing


def render():
    st.title("Доп. инструменты")
    pricing.render()
    st.divider()
    st.subheader("В разработке")
    for title, text in [
        ("Рекомендации к отгрузке FBO/FBW", "Какие товары и сколько везти на склады маркетплейса, исходя из "
                                            "прибыли на штуку и скорости продаж."),
        ("Когортный учёт рекламы", "Реклама и выкупы, привязанные к неделе заказа: показывает итог недели без "
                                   "перекоса «реклама уже списана, а выкупов ещё нет»."),
    ]:
        with card():
            st.markdown(f"**{title}**")
            st.caption(text)
