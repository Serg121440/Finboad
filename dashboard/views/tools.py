"""Доп. инструменты — отдельная вкладка, основной экран остаётся финансовым результатом."""

import streamlit as st

from dashboard.theme import card
from dashboard.nav import can_go, go
from dashboard.views import pricing


def render():
    st.title("Доп. инструменты")
    pricing.render()
    st.divider()
    if can_go("cohorts") and st.button("Выручка по неделям заказа", icon=":material/calendar_month:"):
        go("cohorts")
    st.subheader("В разработке")
    with card():
        st.markdown("**Рекомендации к отгрузке FBO/FBW**")
        st.caption("Какие товары и сколько везти на склады маркетплейса, исходя из "
                   "прибыли на штуку и скорости продаж.")
