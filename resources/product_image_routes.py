"""POST/DELETE /products/<id>/image — register with:
    api.add_resource(ProductImageResource, "/products/<int:product_id>/image")
"""
import logging

from flask import request
from flask_restful import Resource
from flask_jwt_extended import jwt_required

from models import Product
from extensions import db
from utils.tenant import get_tenant_id, is_admin
from utils.product_images import (
    ImageError, process_image, new_paths, thumb_path, upload, delete_files,
)

log = logging.getLogger(__name__)


class ProductImageResource(Resource):

    @jwt_required()
    def post(self, product_id):
        tenant_id = get_tenant_id()
        if not is_admin():
            return {"message": "Admin access required."}, 403

        # Tenant-scoped lookup: Shop A can never touch Shop B's product by guessing an id.
        product = Product.query.filter_by(id=product_id, tenant_id=tenant_id).first_or_404()

        f = request.files.get("image")
        if f is None:
            return {"message": "No image uploaded."}, 400

        main_path, thumb = new_paths(tenant_id, product.id)
        try:
            main_bytes, thumb_bytes = process_image(f)
            upload(main_path, main_bytes)
            try:
                upload(thumb, thumb_bytes)
            except ImageError:
                delete_files([main_path])
                raise
        except ImageError as e:
            return {"message": str(e)}, e.status

        old_path = product.image_path
        product.image_path = main_path
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            delete_files([main_path, thumb])      # don't leave orphans behind
            log.exception("Saving image_path failed (tenant %s, product %s)", tenant_id, product.id)
            return {"message": "Could not save the image. Please try again."}, 500

        if old_path:                              # only after the new one is safely saved
            delete_files([old_path, thumb_path(old_path)])
        return product.to_dict(), 200

    @jwt_required()
    def delete(self, product_id):
        tenant_id = get_tenant_id()
        if not is_admin():
            return {"message": "Admin access required."}, 403

        product = Product.query.filter_by(id=product_id, tenant_id=tenant_id).first_or_404()
        old_path = product.image_path
        if not old_path:
            return product.to_dict(), 200

        product.image_path = None
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            log.exception("Removing image_path failed (tenant %s, product %s)", tenant_id, product.id)
            return {"message": "Could not remove the image."}, 500

        delete_files([old_path, thumb_path(old_path)])
        return product.to_dict(), 200