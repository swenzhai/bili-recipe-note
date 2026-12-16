from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from urllib.request import urlopen
from .branding import default_logo_path, remove_logo, save_logo
from .config import UIConfig, save_config
from .mobile_sync import MobileSyncStore
from .menu_image import MenuImageOptions, generate_menu_images, menu_image_zip
from .web_export import build_web_library_payload, web_library_bytes
from .ui_shared import _clean_error, _lan_ip_address, _open_frame_selection_page


def _render_mobile_client_admin(st, config: UIConfig) -> None:
    st.subheader("手机客户端")
    if st.button("批量 AI 选菜品特写", key="mobile_ai_frames"):
        _open_frame_selection_page(st)
    if st.button("AI 补充菜品介绍", key="mobile_dish_info"):
        st.session_state["_next_page"] = "菜品介绍"
        st.rerun()
    try:
        store = MobileSyncStore(Path.cwd(), out_dir=config.out_dir)
        index_result = store.index_recipes()
    except Exception as exc:  # noqa: BLE001
        st.error(f"同步服务数据初始化失败：{_clean_error(exc)}")
        return

    st.markdown("#### Chef Zhai 家庭厨房（推荐）")
    st.caption("手机直接打开 8765 端口即可加入家庭餐桌；完成点餐后由一台设备认领本餐主厨。")
    st.markdown("#### 餐厅品牌设置")
    st.caption("Logo 会自动压缩为透明 PNG 并保存到工作区。以后只需替换这里的文件，点餐网页和菜单长图都会同步更新。")
    branding_columns = st.columns([1, 1, 1.2])
    with branding_columns[0]:
        config.restaurant_name = st.text_input("餐厅名称", value=config.restaurant_name, key="restaurant_name")
    with branding_columns[1]:
        config.restaurant_subtitle = st.text_input("副标题", value=config.restaurant_subtitle, key="restaurant_subtitle")
    with branding_columns[2]:
        uploaded_logo = st.file_uploader(
            "上传 Logo（PNG/JPG/WebP，≤5 MiB）",
            type=["png", "jpg", "jpeg", "webp"],
            key="restaurant_logo_upload",
        )
    logo_path = default_logo_path()
    if logo_path.is_file():
        preview_columns = st.columns([1, 2, 2])
        preview_columns[0].image(str(logo_path), caption="当前 Logo", width=150)
        if preview_columns[1].button("替换 Logo", type="primary", key="restaurant_logo_replace", disabled=uploaded_logo is None):
            try:
                save_logo(uploaded_logo.getvalue(), Path.cwd())
                config.restaurant_logo_path = "logo.png"
                save_config(config)
                st.success("Logo 已更新，点餐页刷新后立即生效。")
                st.rerun()
            except ValueError as exc:
                st.error(str(exc))
        if preview_columns[2].button("清除 Logo，恢复文字版", key="restaurant_logo_clear"):
            remove_logo(Path.cwd())
            config.restaurant_logo_path = None
            save_config(config)
            st.success("已恢复文字版品牌标识。")
            st.rerun()
    elif uploaded_logo is not None and st.button("上传并启用 Logo", type="primary", key="restaurant_logo_upload_button"):
        try:
            save_logo(uploaded_logo.getvalue(), Path.cwd())
            config.restaurant_logo_path = "logo.png"
            save_config(config)
            st.success("Logo 已启用，点餐页刷新后立即生效。")
            st.rerun()
        except ValueError as exc:
            st.error(str(exc))
    if st.button("保存品牌文字", key="restaurant_branding_save"):
        save_config(config)
        st.success("品牌名称和副标题已保存。")
    with st.expander("高级功能：旧网页版菜谱包"):
        st.caption("仅用于旧离线网页版兼容；新局域网客户端无需手动导入。")
        image_mode_labels = {"all": "全部步骤图", "first": "每道菜仅一张（推荐）", "none": "只导出文字"}
        image_mode = st.radio(
            "图片导出方式", ["first", "none", "all"], format_func=image_mode_labels.get,
            horizontal=True, key="web_library_image_mode",
        )
        try:
            web_payload = build_web_library_payload(store, image_mode=image_mode)
            web_content = web_library_bytes(web_payload)
            st.download_button(
                "下载旧网页版菜谱包", data=web_content,
                file_name="bili-recipe-web-library.json", mime="application/json", width="stretch",
            )
            st.caption(f"{len(web_payload['recipes'])} 道菜谱 · {len(web_content) / (1024 * 1024):.1f} MB")
        except Exception as exc:  # noqa: BLE001
            st.warning(f"网页版菜谱包生成失败：{_clean_error(exc)}")

    st.divider()
    st.markdown("#### 新设备加入与设备管理")
    st.warning("当前使用 HTTP，仅适合可信家庭局域网。不要在公共 Wi-Fi 中开放新设备加入。")

    base_url = st.text_input("手机同步地址", value=f"http://{_lan_ip_address()}:8765")
    current_join_setting = store.self_join_enabled()
    join_enabled = st.toggle(
        "允许局域网新设备自助加入",
        value=current_join_setting,
        help="关闭后，已经加入的设备不受影响；新设备将无法注册。",
    )
    if join_enabled != current_join_setting:
        store.set_self_join_enabled(join_enabled)
        st.rerun()
    if join_enabled:
        st.success("新设备可直接打开下方网址，输入设备名称后加入。")
    else:
        st.info("新设备加入已锁定；已加入设备仍可正常点餐。")
    st.link_button("打开 Chef Zhai 家庭厨房", base_url, type="primary")
    try:
        import qrcode

        st.image(qrcode.make(base_url), caption="二维码只包含家庭厨房网址，可直接分享", width=240)
    except Exception as exc:  # noqa: BLE001
        st.warning(f"网址二维码生成失败：{_clean_error(exc)}")
    try:
        with urlopen("http://127.0.0.1:8765/api/v1/health", timeout=0.8) as response:  # noqa: S310
            health = json.load(response)
        st.success(f"同步 API 正常 · 协议 v{health.get('protocol_version', '?')}")
        indexing = health.get("indexing") or {}
        if indexing.get("last_success"):
            st.caption(f"菜谱索引最近成功同步：{indexing['last_success']}")
        if indexing.get("status") == "degraded":
            st.warning(
                f"菜谱索引暂时失败，已连续失败 {indexing.get('consecutive_failures', 0)} 次；"
                f"将在 {indexing.get('next_retry_seconds', 0):g} 秒后自动重试。"
            )
            if indexing.get("last_error"):
                st.caption(str(indexing["last_error"]))
    except Exception:  # noqa: BLE001
        st.warning(
            "同步 API 当前不可访问；请使用对应系统的一键启动器（Linux: start-ui-linux.sh；"
            "macOS: start-ui-mac.command）启动管理页和同步服务。"
        )
    metrics = st.columns(4)
    metrics[0].metric("菜谱", index_result["indexed"])
    metrics[1].metric("服务修订", store.current_revision())
    metrics[2].metric("已配对设备", len([item for item in store.list_devices() if not item["revoked_at"]]))
    metrics[3].metric("待解决冲突", len(store.list_conflicts()))
    if index_result["duplicates"]:
        st.warning("发现重复菜谱身份，手机客户端只发布最近修改的一份。")
        st.json(index_result["duplicates"])

    st.markdown("#### 点餐菜单管理")
    indexed_recipes = store.list_indexed_recipes()
    published_count = len([item for item in indexed_recipes if item["published"]])
    recommended_count = len([item for item in indexed_recipes if item["recommended"]])
    st.caption(
        f"当前上架 {published_count} / {len(indexed_recipes)} 道 · 主厨推荐 {recommended_count} 道。"
        "标记推荐会自动上架；下架会自动取消推荐。已经点入本餐的菜仍保留名称和图片。"
    )
    publication_filters = st.columns([3, 2, 2])
    publication_query = publication_filters[0].text_input(
        "筛选菜谱", placeholder="输入菜名或原分类", key="mobile_publication_query"
    ).strip().lower()
    publication_status = publication_filters[1].selectbox(
        "上架状态", ["全部", "已上架", "已下架"], key="mobile_publication_status"
    )
    recommendation_status = publication_filters[2].selectbox(
        "推荐状态", ["全部", "主厨推荐", "未推荐"], key="mobile_recommendation_status"
    )
    visible_recipes = [
        item for item in indexed_recipes
        if (
            not publication_query
            or publication_query in str(item["title"]).lower()
            or publication_query in str(item.get("category") or "").lower()
        ) and (
            publication_status == "全部"
            or (publication_status == "已上架" and item["published"])
            or (publication_status == "已下架" and not item["published"])
        ) and (
            recommendation_status == "全部"
            or (recommendation_status == "主厨推荐" and item["recommended"])
            or (recommendation_status == "未推荐" and not item["recommended"])
        )
    ]
    editor_scope = hashlib.sha256(
        "\n".join(str(item["id"]) for item in visible_recipes).encode("utf-8")
    ).hexdigest()[:12]
    bulk_publication_columns = st.columns(4)
    if visible_recipes and bulk_publication_columns[0].button(
        "当前筛选全部上架", key=f"mobile_publish_filtered_{editor_scope}", width="stretch"
    ):
        changed = store.set_recipe_publications({str(item["id"]): True for item in visible_recipes})
        st.success(f"已上架 {changed} 道菜。")
        st.rerun()
    if visible_recipes and bulk_publication_columns[1].button(
        "当前筛选全部下架", key=f"mobile_unpublish_filtered_{editor_scope}", width="stretch"
    ):
        changed = store.set_recipe_publications({str(item["id"]): False for item in visible_recipes})
        st.success(f"已下架 {changed} 道菜。")
        st.rerun()
    if visible_recipes and bulk_publication_columns[2].button(
        "设为主厨推荐", key=f"mobile_recommend_filtered_{editor_scope}", width="stretch"
    ):
        changed = store.set_recipe_recommendations({str(item["id"]): True for item in visible_recipes})
        st.success(f"已推荐 {changed} 道菜，并确保它们处于上架状态。")
        st.rerun()
    if visible_recipes and bulk_publication_columns[3].button(
        "取消主厨推荐", key=f"mobile_unrecommend_filtered_{editor_scope}", width="stretch"
    ):
        changed = store.set_recipe_recommendations({str(item["id"]): False for item in visible_recipes})
        st.success(f"已取消 {changed} 道推荐。")
        st.rerun()
    with st.form("mobile_recipe_publications"):
        edited_publications = st.data_editor(
            [
                {
                    "上架": bool(item["published"]),
                    "主厨推荐": bool(item["recommended"]),
                    "菜谱": item["title"],
                    "原分类": item.get("category") or "未分类",
                }
                for item in visible_recipes
            ],
            hide_index=True,
            disabled=["菜谱", "原分类"],
            width="stretch",
            height=min(520, max(180, 38 * (len(visible_recipes) + 1))),
            key=f"mobile_recipe_publication_editor_{editor_scope}",
        )
        save_publications = st.form_submit_button("保存上下架状态", type="primary")
    if save_publications:
        updates = {
            str(recipe["id"]): {
                "published": bool(row.get("上架")),
                "recommended": bool(row.get("主厨推荐")),
            }
            for recipe, row in zip(visible_recipes, edited_publications)
            if (
                bool(row.get("上架")) != bool(recipe["published"])
                or bool(row.get("主厨推荐")) != bool(recipe["recommended"])
            )
        }
        changed = store.set_recipe_menu_states(updates)
        st.success(f"已更新 {changed} 道菜的菜单状态，移动端会自动同步。")
        st.rerun()
    if published_count < len(indexed_recipes) and st.button("恢复全部上架", key="mobile_publish_all"):
        changed = store.set_recipe_publications({str(item["id"]): True for item in indexed_recipes})
        st.success(f"已恢复 {changed} 道菜。")
        st.rerun()

    st.markdown("##### 菜谱快速审核")
    st.caption("归类、标题修正、菜品分类、选图和裁剪已集中到快速审核，不再在菜单管理页重复操作。")
    if st.button("打开快速审核", type="primary", key="mobile_open_quick_review"):
        st.session_state["_next_page"] = "快速审核"
        st.rerun()

    st.markdown("##### 导出常用菜单图片")
    st.caption(
        "当前已上架菜品就是本阶段的常用菜单。可生成适合微信转发的精美长图，或生成 300 DPI 的 A4 分页图片用于打印。"
    )
    if published_count > 40:
        st.info(
            f"当前上架 {published_count} 道，导出的菜单会比较长。"
            "如需给客户使用，建议先通过上方筛选和批量下架精简到 15–30 道。"
        )
    with st.form("mobile_menu_image_generator"):
        menu_text_columns = st.columns(2)
        menu_title = menu_text_columns[0].text_input(
            "菜单标题", value="Chef Zhai · 本周菜单", key="mobile_menu_image_title"
        )
        menu_subtitle = menu_text_columns[1].text_input(
            "副标题", value="主厨精选 · 新鲜现做", key="mobile_menu_image_subtitle"
        )
        menu_footer = st.text_input(
            "页脚说明",
            value="请直接回复菜名预订 · 菜品以当日供应为准",
            help="可以改为联系电话、取餐说明或菜单有效期。",
            key="mobile_menu_image_footer",
        )
        menu_option_columns = st.columns(2)
        menu_image_format = menu_option_columns[0].radio(
            "图片用途",
            ["share", "print"],
            format_func={"share": "分享长图", "print": "A4 高清打印"}.get,
            horizontal=True,
            key="mobile_menu_image_format",
        )
        include_menu_photos = menu_option_columns[1].toggle(
            "显示菜品缩略图",
            value=True,
            help="没有可用图片的菜品会使用统一的文字占位图。",
            key="mobile_menu_image_photos",
        )
        generate_menu_image = st.form_submit_button("生成常用菜单图片", type="primary", width="stretch")

    menu_signature = hashlib.sha256(
        "\n".join(
            f"{item['id']}:{int(item['published'])}:{int(item['recommended'])}:{item['updated_at']}"
            for item in indexed_recipes
        ).encode("utf-8")
    ).hexdigest()
    if generate_menu_image:
        try:
            asset_cache: dict[str, tuple[Path, str] | None] = {}

            def resolve_menu_asset(digest: str) -> tuple[Path, str] | None:
                if digest not in asset_cache:
                    asset_cache[digest] = store.asset_path(digest)
                return asset_cache[digest]

            result = generate_menu_images(
                store.list_recipes(),
                resolve_menu_asset,
                MenuImageOptions(
                    title=menu_title.strip() or "Chef Zhai 常用菜单",
                    subtitle=menu_subtitle.strip(),
                    brand_name=config.restaurant_name,
                    brand_subtitle=config.restaurant_subtitle,
                    footer=menu_footer.strip(),
                    image_format=menu_image_format,
                    include_photos=include_menu_photos,
                    logo_path=str(default_logo_path()) if default_logo_path().is_file() else None,
                ),
            )
            st.session_state["mobile_menu_image_result"] = {
                "signature": menu_signature,
                "result": result,
            }
        except Exception as exc:  # noqa: BLE001
            st.error(f"菜单图片生成失败：{_clean_error(exc)}")

    generated_menu = st.session_state.get("mobile_menu_image_result")
    if isinstance(generated_menu, dict) and generated_menu.get("signature") == menu_signature:
        result = generated_menu.get("result")
        if result and result.files:
            st.success(
                f"已生成 {result.recipe_count} 道菜、{result.category_count} 个分类、"
                f"{len(result.files)} 张图片。"
            )
            preview_columns = st.columns(min(2, len(result.files)))
            for index, file in enumerate(result.files[:2]):
                preview_columns[index].image(file.content, caption=f"预览 · 第 {index + 1} 张", width="stretch")
            if len(result.files) == 1:
                file = result.files[0]
                st.download_button(
                    "下载菜单图片",
                    data=file.content,
                    file_name=file.name,
                    mime=file.mime_type,
                    width="stretch",
                )
            else:
                st.download_button(
                    f"打包下载全部 {len(result.files)} 张 A4 图片",
                    data=menu_image_zip(result),
                    file_name="chef-zhai-menu-a4.zip",
                    mime="application/zip",
                    width="stretch",
                )
                with st.expander("单独下载每一页"):
                    for file in result.files:
                        st.download_button(
                            f"下载 {file.name}",
                            data=file.content,
                            file_name=file.name,
                            mime=file.mime_type,
                            key=f"download_{file.name}",
                            width="stretch",
                        )
    elif generated_menu:
        st.warning("上架或推荐状态已变化，请重新生成菜单图片以使用最新菜品。")

    with st.expander("兼容功能：为旧 Flutter 客户端生成一次性配对数据"):
        if st.button("生成 10 分钟配对数据"):
            credential = store.issue_pairing_credential(base_url)
            st.session_state["mobile_pairing_payload"] = credential.qr_payload()
            st.session_state["mobile_pairing_expires"] = credential.expires_at
        pairing_payload = st.session_state.get("mobile_pairing_payload")
        if isinstance(pairing_payload, str):
            st.caption(f"有效期至：{st.session_state.get('mobile_pairing_expires', '')}")
            st.code(pairing_payload, language="json")

    st.markdown("#### 已配对设备")
    devices = store.list_devices()
    if not devices:
        st.info("还没有配对设备。")
    for device in devices:
        columns = st.columns([3, 3, 1])
        columns[0].write(f"**{device['name']}**")
        columns[1].caption(f"最近连接：{device['last_seen_at']}")
        if device["revoked_at"]:
            columns[2].caption("已撤销")
        elif columns[2].button("撤销", key=f"mobile_revoke_{device['id']}"):
            store.revoke_device(str(device["id"]))
            st.rerun()

    st.markdown("#### 实践日志")
    recipes = store.list_recipes()
    recipe_titles = {str(item["id"]): str(item.get("title") or item["id"]) for item in recipes}
    logs = store.list_practice_logs()
    if not logs:
        st.info("手机客户端同步心得后会显示在这里。")
    else:
        labels = {
            str(item["id"]): f"{recipe_titles.get(str(item['recipe_id']), '未知菜谱')} · {item['cooked_on']} · {item['notes'][:24]}"
            for item in logs
        }
        selected_id = st.selectbox("选择日志", list(labels), format_func=labels.get)
        selected = next(item for item in logs if item["id"] == selected_id)
        if selected.get("photo_sha256"):
            found = store.asset_path(str(selected["photo_sha256"]))
            if found:
                st.image(str(found[0]), caption="实践照片", width=320)
        outcome_values = ["", "success", "partial", "failed"]
        outcome_labels = {"": "未填写", "success": "成功", "partial": "部分成功", "failed": "失败"}
        with st.form(f"mobile_log_{selected_id}"):
            cooked_on = st.date_input("实践日期", value=datetime.strptime(selected["cooked_on"], "%Y-%m-%d").date())
            outcome = st.selectbox(
                "结果", outcome_values, index=outcome_values.index(selected.get("outcome") or ""), format_func=outcome_labels.get
            )
            rating = st.selectbox("评分", [None, 1, 2, 3, 4, 5], index=int(selected.get("rating") or 0))
            notes = st.text_area("心得", value=selected["notes"], height=140, max_chars=5000)
            save_log = st.form_submit_button("保存并同步", type="primary", disabled=not notes.strip())
        if save_log:
            store.admin_save_practice_log(
                {
                    **selected,
                    "cooked_on": cooked_on.isoformat(),
                    "outcome": outcome or None,
                    "rating": rating,
                    "notes": notes.strip(),
                }
            )
            st.success("已保存，手机客户端下次同步时会收到更新。")
            st.rerun()
        confirm_delete = st.checkbox("确认软删除这条日志", key=f"mobile_delete_confirm_{selected_id}")
        if st.button("软删除日志", disabled=not confirm_delete, key=f"mobile_delete_{selected_id}"):
            store.admin_delete_practice_log(selected_id)
            st.rerun()

    conflicts = store.list_conflicts()
    st.markdown("#### 同步冲突")
    if not conflicts:
        st.success("没有待解决冲突。")
    for conflict in conflicts:
        with st.expander(f"日志 {conflict['entity_id']} · {conflict['created_at']}"):
            left, right = st.columns(2)
            left.markdown("**服务器版本**")
            left.json(conflict["server"])
            right.markdown("**离线传入版本**")
            right.json(conflict["incoming"])
            merged_text = st.text_area(
                "手工合并 JSON",
                value=json.dumps(conflict["incoming"], ensure_ascii=False, indent=2),
                key=f"conflict_merged_payload_{conflict['id']}",
            )
            keep_server, keep_incoming, use_merged = st.columns(3)
            if keep_server.button("保留服务器版本", key=f"conflict_server_{conflict['id']}"):
                store.resolve_conflict(str(conflict["id"]), "server")
                st.rerun()
            if keep_incoming.button("采用离线版本", key=f"conflict_incoming_{conflict['id']}"):
                store.resolve_conflict(str(conflict["id"]), "incoming")
                st.rerun()
            if use_merged.button("应用手工合并", key=f"conflict_merged_{conflict['id']}"):
                try:
                    merged = json.loads(merged_text)
                    if not isinstance(merged, dict):
                        raise ValueError("合并结果必须是 JSON 对象")
                    store.resolve_conflict(str(conflict["id"]), "merged", merged)
                except Exception as exc:  # noqa: BLE001
                    st.error(f"合并失败：{_clean_error(exc)}")
                else:
                    st.rerun()
